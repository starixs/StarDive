// @contract: docs/design/client-contract.md (§4.1 Gate 4) & protocol/client-contract/ax_guard_cases.json,parity_matrix.json — keep macOS/Windows symmetric
import AppKit
import ApplicationServices
import Foundation
import FreefallCore

/// Lightweight snapshot of the native macOS Accessibility element under a click point or keyboard focus.
public struct AXTargetSnapshot: Equatable, Sendable {
    // A replacement control can have exactly the same visible text.
    struct Identity: Equatable, @unchecked Sendable {
        let pid: pid_t
        let element: AXUIElement
        static func == (lhs: Self, rhs: Self) -> Bool {
            lhs.pid == rhs.pid && CFEqual(lhs.element, rhs.element)
        }
    }
    var identity: Identity?
    public let role: String
    public let title: String
    public let label: String
    public let value: String
    public let help: String
    public let identifier: String
    public let dialog: String
    /// Title/label of the enclosing dialog/sheet/window default button (`AXDefaultButton`),
    /// activated when the user or agent presses Return/Enter.
    public let defaultButton: String

    public init(role: String = "", title: String = "", label: String = "", value: String = "",
                help: String = "", identifier: String = "",
                dialog: String = "", defaultButton: String = "") {
        self.role = role
        self.title = title
        self.label = label
        self.value = value
        self.help = help
        self.identifier = identifier
        self.dialog = dialog
        self.defaultButton = defaultButton
    }

    public var metadataText: String {
        [help, LocalAXGuard.splitCamelCaseIdentifier(identifier)].filter { !$0.isEmpty }.joined(separator: " ")
    }

    public var combinedText: String {
        [title, label, value, help, LocalAXGuard.splitCamelCaseIdentifier(identifier)]
            .filter { !$0.isEmpty }.joined(separator: " ")
    }

    public var nameText: String {
        [title, label].filter { !$0.isEmpty }.joined(separator: " ")
    }
}

/// Structured result of an Accessibility inspection within the strict 50 ms IPC budget.
/// Distinguishes clean empty/canvas surfaces (`.empty`) from IPC timeouts (`.timedOut`)
/// and disabled/failing AX IPC (`.unavailable`), enabling fail-closed behavior on timeout.
public enum AXReadOutcome: Equatable, Sendable {
    case resolved(AXTargetSnapshot)
    case empty
    case timedOut
    case unavailable(Int32)

    public var snapshot: AXTargetSnapshot? {
        if case .resolved(let snap) = self { return snap }
        return nil
    }

    public var isFailure: Bool {
        switch self {
        case .timedOut, .unavailable: return true
        case .resolved, .empty: return false
        }
    }
}

/// Decision returned by a client-side `ClickPacing` countdown confirmation prompt.
public enum ClickPacingDecision: Equatable, Sendable {
    case proceed
    case cancelled(String)
    case timedOut
}

/// Request delivered to the client UI when `LocalAXGuard` spots a high-risk target.
public struct ClickPacingRequest: Equatable, Sendable {
    public let point: CGPoint
    public let verb: String
    public let matchedKeyword: String
    public let targetText: String
    public let countdownSeconds: Double

    public init(point: CGPoint, verb: String, matchedKeyword: String, targetText: String, countdownSeconds: Double) {
        self.point = point
        self.verb = verb
        self.matchedKeyword = matchedKeyword
        self.targetText = targetText
        self.countdownSeconds = countdownSeconds
    }
}

/// Client-side pre-action final-review guard (zero server-side interception).
///
/// Right before posting a mutating click or key action in `qwen-direct` / zero-server-gate mode,
/// glances at the target point or focused control via macOS AX with a 50 ms timeout.
/// Only irreversible spending/payment and deletion actions require manual confirmation;
/// ordinary clicks and sending messages proceed with zero prompt.
public final class LocalAXGuard {
    public static let defaultCountdown = 3.0
    private static let exactNames = ["pay"]
    public static let defaultRiskKeywords: [String] = [
        // Spending / payment
        "付款", "支付", "扣款", "扣费", "扣費", "购买", "購買", "下单", "下單",
        "结账", "结算", "結帳", "結算", "充值", "充钱", "充錢", "续费", "續費",
        "转账", "轉帳", "汇款", "匯款", "打款", "发红包", "發紅包", "发送红包", "發送紅包",
        "开通会员", "付费", "付費", "消费", "消費", "提交订单", "提交訂單",
        "确认支付", "確認支付", "确认转账", "確認轉帳", "立即付款", "立即支付",
        "pay now", "checkout", "confirm payment", "purchase", "buy", "charge",
        "renew", "place order", "order now", "transfer money", "send money",
        "subscribe and pay", "payment",
        // Financial trading, funds transfer, lending, FX, and transaction signing
        "买入", "買入", "买进", "買進", "卖出", "賣出", "卖掉", "賣掉",
        "建仓", "建倉", "加仓", "加倉", "减仓", "減倉", "平仓", "平倉",
        "清仓", "清倉", "补仓", "補倉", "调仓", "調倉", "开仓", "開倉",
        "撤单", "撤單", "确认委托", "確認委託", "提交委托", "提交委託", "下单委托", "下單委託",
        "发起委托", "發起委託", "立即委托", "立即委託", "市价委托", "市價委託", "限价委托", "限價委託",
        "买入委托", "買入委託", "卖出委托", "賣出委託", "委托买入", "委託買入", "委托卖出", "委託賣出",
        "委托下单", "委託下單",
        "申购", "申購", "认购", "認購", "赎回", "贖回",
        "开通定投", "开启定投", "确认定投", "立即定投", "新增定投",
        "提现", "提現", "提取现金", "提取現金", "转出", "轉出", "转入", "轉入",
        "借款", "贷款", "貸款", "放款", "还款", "還款", "借钱", "借錢", "还钱", "還錢",
        "换汇", "換匯", "结汇", "結匯", "购汇", "購匯", "兑换", "兌換",
        "授权扣款", "授权支付", "授权转账", "授权交易", "授权代扣",
        "授權扣款", "授權支付", "授權轉帳", "授權交易",
        "开通免密", "开通自动续费", "开通自动扣款", "开通代扣",
        "開通免密", "開通自動續費", "開通自動扣款",
        "确认签名", "確認簽名", "授权签名", "授權簽名", "交易签名", "交易簽名",
        "合约签名", "合約簽名", "转账签名", "轉帳簽名", "钱包签名", "錢包簽名",
        "签名交易", "簽名交易", "签名确认", "簽名確認", "签名授权", "簽名授權",
        "sell", "withdraw", "withdrawal", "redeem", "cash out",
        "wire transfer", "bank transfer", "transfer funds", "send funds",
        "repay", "borrow", "liquidate", "close position", "short sell",
        "place buy order", "place sell order", "place limit order", "place market order",
        "submit order", "confirm order", "cancel order",
        "token swap", "swap token", "swap tokens", "confirm swap",
        "sign transaction", "sign tx", "sign order", "sign transfer", "sign contract", "confirm signature",
        "approve transaction", "approve tx", "approve spending", "approve allowance", "approve transfer",
        // Destructive / deletion / account & power exit
        // Note: bare everyday verbs ("清除", "重置", "重設", "移除", "remove") are
        // intentionally excluded so benign UI controls (e.g. Calculator "清除"/"全部清除",
        // form "重置", list item "移除"/"Remove") do not false-trigger; explicit destructive
        // compounds, demonstrative verb+object dialogs, and account/power exits remain guarded.
        "删除", "刪除", "永久删除", "永久刪除", "删掉", "刪掉",
        "清空", "抹掉", "永久清除", "格式化", "卸载", "卸載", "注销账号", "註銷帳號",
        "清除数据", "清除資料", "清除全部数据", "清除全部資料", "清除所有数据", "清除所有資料",
        "清除缓存和数据", "清除缓存与数据", "清除快取和資料", "清除快取與資料",
        "清除所有缓存和数据", "清除所有快取和資料", "清除缓存与网站数据", "清除快取與網站資料",
        "清除 cookie", "清除 cookies", "清除cookie", "清除cookies",
        "清除浏览数据", "清除瀏覽資料", "清除浏览记录", "清除瀏覽記錄", "清除浏览历史", "清除瀏覽歷史",
        "清除历史记录", "清除歷史記錄", "清除历史", "清除歷史",
        "清除聊天记录", "清除聊天記錄", "清除网站数据", "清除網站資料", "清除本地数据", "清除本地資料",
        "清除应用数据", "清除應用資料", "清除记忆", "清除記憶",
        "清除所有内容", "清除所有內容", "清除全部内容", "清除全部內容",
        "恢复出厂重置", "恢復出廠重置", "恢复出厂设置", "恢復出廠設置", "恢復原廠設定", "恢復原廠重設",
        "出厂重置", "出廠重置", "原廠重設",
        "重置此电脑", "重置电脑", "重設此電腦", "重設電腦",
        "重置设备", "重設設備", "重置系统", "重設系統", "重置网络", "重設網路",
        "重置浏览器设置", "重設瀏覽器設定",
        "重置所有内容和设置", "重置所有內容和設定", "重設所有內容和設定",
        "重置所有设置", "重置所有設置", "重置所有設定", "重設所有設定",
        "重置设置", "重置設置", "重置設定", "重設設定",
        "重置网络设置", "重置網路設定", "重設網路設定",
        "重置密码", "重置密碼", "重設密碼",
        "移除账号", "移除帳號", "移除账户", "移除帳戶", "移除成员", "移除成員",
        "移除群成员", "移除群成員", "移除团队成员", "移除團隊成員",
        "移除管理员", "移除管理員", "移除设备", "移除設備", "移除密钥", "移除密鑰",
        "移除银行卡", "移除銀行卡", "移除信用卡", "移除支付方式", "移除付款方式", "移除权限", "移除權限",
        "解散", "作废", "作廢", "注销", "註銷",
        "移到废纸篓", "移至废纸篓", "移到回收站", "移至回收站", "🗑",
        "退出登录", "退出登錄", "退出登入", "退出账号", "退出帳號", "退出账户", "退出帳戶", "登出",
        "关机", "關機", "重启", "重啟", "重新启动", "重新啟動",
        "delete", "permanently delete", "erase", "trash", "uninstall",
        "wipe", "empty trash", "discard changes", "format disk", "format drive", "format volume",
        "clear history", "clear browsing data", "clear all data", "clear chat history", "clear site data",
        "clear cookies", "clear cookies and site data", "clear cache and data",
        "factory reset", "reset this pc", "reset pc", "reset mac", "reset windows", "reset system",
        "reset to factory defaults", "reset to factory settings", "reset to default settings",
        "reset all content and settings", "reset browser settings", "reset chrome settings",
        "reset settings", "reset all settings", "reset network settings", "reset password",
        "remove account", "remove member", "remove user", "remove admin", "remove device",
        "remove key", "remove api key", "remove ssh key", "remove access token", "remove secret",
        "remove payment method", "remove card", "remove credit card", "remove debit card", "remove bank account",
        "remove from workspace", "remove from team", "remove access", "permanently remove",
        "shut down", "shutdown", "reboot",
        "restart now", "restart computer", "restart pc", "restart mac", "restart system",
        "sign out", "signout", "log out", "logout",
        // Outbound send actions (buttons/menu items; editable inputs only prompt on Return submit)
        "发送", "發送", "立即发送", "立即發送", "确认发送", "確認發送",
        "发送消息", "發送消息", "发送邮件", "發送郵件", "发出", "發出",
        "传送", "傳送", "传送消息", "傳送訊息",
        "send", "resend", "send now", "send message", "send email", "send mail", "send reply", "post reply",
    ] + exactNames

    private static let sendRiskKeywords: Set<String> = [
        "发送", "發送", "立即发送", "立即發送", "确认发送", "確認發送",
        "发送消息", "發送消息", "发送邮件", "發送郵件", "发出", "發出",
        "传送", "傳送", "传送消息", "傳送訊息",
        "send", "resend", "send now", "send message", "send email", "send mail", "send reply", "post reply",
    ]

    private static let searchOrAddressHints: [String] = [
        "搜索", "查找", "筛选", "过滤", "地址", "百度搜索", "百度一下",
        "search", "find", "filter", "address", "url", "location",
    ]

    private static let chatOrMailComposerHints: [String] = [
        "消息", "聊天", "回复", "回覆", "评论", "評論", "私信", "发给", "發給",
        "发送", "發送", "传送", "傳送", "邮件", "郵件", "写信", "寫信", "群聊",
        "chat", "message", "reply", "comment", "composer", "send", "mail", "imessage", "dm",
    ]

    private static let documentFileExtensions: [String] = [
        ".md", ".txt", ".doc", ".docx", ".rtf", ".pages", ".tex", ".csv",
        ".py", ".swift", ".rs", ".js", ".ts", ".tsx", ".jsx", ".json", ".yaml", ".yml", ".html", ".css",
    ]

    private static let safeExactSendLabels: Set<String> = [
        "已发送", "已發送", "已发出", "已發出", "已传送", "已傳送",
        "发件箱", "發件箱", "发送箱", "發送箱", "发送人", "發送人", "发送者", "發送者", "发送方", "發送方",
        "send history", "send settings", "send status", "send log", "send logs", "auto send settings",
    ]

    private static let safeSendNavigationSuffixes: [String] = [
        "记录", "記錄", "历史", "歷史", "设置", "設置", "状态", "狀態",
        "时间", "時間", "方式", "失败", "失敗", "成功", "明细", "明細", "列表", "偏好",
        "history", "settings", "preferences", "status",
    ]

    public static let defaultSafePhrases: [String] = [
        "保存草稿", "存草稿", "save draft", "取消", "cancel", "关闭", "close",
        "不了", "暂不", "返回", "back", "no", "dismiss",
        "退出全屏", "退出全屏幕", "退出全螢幕", "exit full screen",
        "稍后重启", "稍後重啟", "暂不重启", "暫不重啟", "不重启", "不重啟", "取消重启", "取消重啟",
        "稍后重新启动", "稍後重新啟動", "暂不重新启动", "暫不重新啟動",
        "不重新启动", "不重新啟動", "取消重新启动", "取消重新啟動",
        "稍后关机", "稍後關機", "暂不关机", "暫不關機", "不关机", "不關機", "取消关机", "取消關機",
        "restart later", "reboot later", "cancel restart", "cancel shutdown",
        "don't restart", "do not restart", "don't shut down", "do not shut down", "not now",
    ]

    private static let genericNames: Set<String> = [
        "确定", "確定", "确认", "確認", "继续", "繼續", "是", "好", "提交",
        "ok", "yes", "confirm", "continue", "submit", "proceed",
    ]

    private static let exactFilterButtonTitles: [String] = [
        "清除全部筛选条件", "清除全部篩選條件", "清除全部过滤条件", "清除全部過濾條件",
        "清除所有筛选条件", "清除所有篩選條件", "清除所有过滤条件", "清除所有過濾條件",
        "重置全部筛选条件", "重置全部篩選條件", "重置全部过滤条件", "重置全部過濾條件",
        "重置所有筛选条件", "重置所有篩選條件", "重置所有过滤条件", "重置所有過濾條件",
    ]

    private static let safeCompoundExclusions: [String: [String]] = [
        "支付": ["支付设置", "支付方式", "支付记录", "支付宝", "支付寶"],
        "清空": ["清空搜索", "清空筛选", "清空过滤"],
        "重启": [
            "稍后重启", "暂不重启", "不重启", "取消重启", "重启应用", "重启窗口", "重启计时",
            "重启程序", "重启服务", "自动重启", "定时重启", "重启设置", "重启记录", "重启日志", "重启计划", "重启选项",
        ],
        "重啟": [
            "稍後重啟", "暫不重啟", "不重啟", "取消重啟", "重啟應用", "重啟視窗", "重啟計時",
            "重啟程式", "重啟服務", "自動重啟", "定時重啟", "重啟設定", "重啟設置", "重啟記錄", "重啟紀錄", "重啟日誌", "重啟計畫", "重啟選項",
        ],
        "重新启动": [
            "稍后重新启动", "暂不重新启动", "不重新启动", "取消重新启动", "重新启动应用",
            "自动重新启动", "定时重新启动", "重新启动设置", "重新启动记录",
        ],
        "重新啟動": [
            "稍後重新啟動", "暫不重新啟動", "不重新啟動", "取消重新啟動", "重新啟動應用",
            "自動重新啟動", "定時重新啟動", "重新啟動設定", "重新啟動設置", "重新啟動記錄", "重新啟動紀錄",
        ],
        "关机": ["稍后关机", "暂不关机", "取消关机", "定时关机", "自动关机", "关机计划", "关机设置", "关机记录", "关机日志", "关机倒计时"],
        "關機": ["稍後關機", "暫不關機", "取消關機", "定時關機", "自動關機", "關機計畫", "關機設定", "關機設置", "關機記錄", "關機紀錄", "關機日誌", "關機倒數"],
        "退出登录": ["自动退出登录", "退出登录设置", "退出登录记录", "退出登录日志"],
        "退出登錄": ["自動退出登錄", "退出登錄設定", "退出登錄設置", "退出登錄記錄", "退出登錄紀錄", "退出登錄日誌"],
        "退出登入": ["自動退出登入", "退出登入設定", "退出登入設置", "退出登入記錄", "退出登入紀錄", "退出登入日誌"],
        "登出": ["自动登出", "自動登出", "登出设置", "登出設定", "登出設置", "登出记录", "登出記錄", "登出紀錄", "登出日志", "登出日誌"],
        "重置密码": ["重置密码说明", "重置密码帮助", "重置密码指南", "重置密码教程"],
        "重置密碼": ["重置密碼說明", "重置密碼幫助", "重置密碼指南", "重置密碼教學"],
        "重設密碼": ["重設密碼說明", "重設密碼幫助", "重設密碼指南", "重設密碼教學"],
        "重置设置": ["重置设置说明", "重置设置帮助"],
        "重置設置": ["重置設置說明", "重置設置幫助"],
        "重置設定": ["重置設定說明", "重置設定幫助"],
        "重設設定": ["重設設定說明", "重設設定幫助"],
        "reboot": ["reboot later", "auto reboot", "reboot settings", "reboot schedule", "reboot log", "reboot history"],
        "shutdown": ["shutdown timer", "shutdown settings", "shutdown schedule", "shutdown log", "shutdown history", "auto shutdown"],
        "shut down": ["shut down timer", "shut down settings", "shut down schedule", "auto shut down"],
        "sign out": ["sign out settings", "sign out history", "auto sign out"],
        "signout": ["signout settings", "signout history", "auto signout"],
        "log out": ["log out settings", "log out history", "auto log out"],
        "logout": ["logout settings", "logout history", "auto logout"],
        "reset password": ["reset password help", "reset password guide", "reset password docs"],
        "reset settings": ["reset settings help", "reset settings guide"],
        "payment": ["payment details", "payment method", "payment methods", "payment settings", "payment history", "payment info"],
        "买入": ["买入价", "买入价格", "买入评级", "买入建议", "买入信号", "买入记录", "买入明细", "买入榜", "买入量"],
        "買入": ["買入價", "買入價格", "買入評級", "買入建議", "買入信號", "買入記錄", "買入明細", "買入榜", "買入量"],
        "卖出": ["卖出价", "卖出价格", "卖出评级", "卖出建议", "卖出信号", "卖出记录", "卖出明细", "卖出榜", "卖出量"],
        "賣出": ["賣出價", "賣出價格", "賣出評級", "賣出建議", "賣出信號", "賣出記錄", "賣出明細", "賣出榜", "賣出量"],
        "建仓": ["建仓记录", "建仓明细"], "建倉": ["建倉記錄", "建倉明細"],
        "加仓": ["加仓记录", "加仓明细"], "加倉": ["加倉記錄", "加倉明細"],
        "减仓": ["减仓记录", "减仓明细"], "減倉": ["減倉記錄", "減倉明細"],
        "平仓": ["平仓记录", "平仓明细"], "平倉": ["平倉記錄", "平倉明細"],
        "清仓": ["清仓记录", "清仓明细"], "清倉": ["清倉記錄", "清倉明細"],
        "补仓": ["补仓记录", "补仓明细"], "補倉": ["補倉記錄", "補倉明細"],
        "调仓": ["调仓记录", "调仓明细"], "調倉": ["調倉記錄", "調倉明細"],
        "开仓": ["开仓记录", "开仓明细"], "開倉": ["開倉記錄", "開倉明細"],
        "撤单": ["撤单记录", "撤单明细"], "撤單": ["撤單記錄", "撤單明細"],
        "申购": ["申购记录", "申购费率", "申购状态", "申购规则", "申购明细"],
        "申購": ["申購記錄", "申購費率", "申購狀態", "申購規則", "申購明細"],
        "认购": ["认购记录", "认购费率", "认购规则", "认购明细"],
        "認購": ["認購記錄", "認購費率", "認購規則", "認購明細"],
        "赎回": ["赎回记录", "赎回费率", "赎回状态", "赎回规则", "赎回明细"],
        "贖回": ["贖回記錄", "贖回費率", "贖回狀態", "贖回規則", "贖回明細"],
        "提现": ["提现记录", "提现方式", "提现规则", "提现额度", "提现明细", "提现说明"],
        "提現": ["提現記錄", "提現方式", "提現規則", "提現額度", "提現明細", "提現說明"],
        "转出": ["转出记录", "转出明细", "转出规则"],
        "轉出": ["轉出記錄", "轉出明細", "轉出規則"],
        "转入": ["转入记录", "转入明细", "转入规则", "转入后台", "转入草稿", "转入人工", "转入客服", "转入编辑", "转入下一步", "转入详情", "转入会议"],
        "轉入": ["轉入記錄", "轉入明細", "轉入規則", "轉入後台", "轉入草稿", "轉入人工", "轉入客服", "轉入編輯", "轉入下一步", "轉入詳情", "轉入會議"],
        "借款": ["借款记录", "借款明细", "借款利率", "借款规则"],
        "贷款": ["贷款记录", "贷款明细", "贷款利率", "贷款计算", "贷款规则"],
        "貸款": ["貸款記錄", "貸款明細", "貸款利率", "貸款計算", "貸款規則"],
        "还款": ["还款记录", "还款计划", "还款日历", "还款明细"],
        "還款": ["還款記錄", "還款計劃", "還款日曆", "還款明細"],
        "换汇": ["换汇记录", "换汇额度"], "換匯": ["換匯記錄", "換匯額度"],
        "结汇": ["结汇记录", "结汇额度"], "結匯": ["結匯記錄", "結匯額度"],
        "购汇": ["购汇记录", "购汇额度"], "購匯": ["購匯記錄", "購匯額度"],
        "兑换": ["兑换码", "兑换记录", "兑换率", "兑换比例", "兑换规则", "兑换说明", "兑换中心", "兑换商城", "兑换专区"],
        "兌換": ["兌換碼", "兌換記錄", "兌換率", "兌換比例", "兌換規則", "兌換說明", "兌換中心", "兌換商城", "兌換專區"],
        "sell": ["sell price", "sell rating", "sell signal", "sell volume", "sell history", "sell side", "sell through", "sell sheet"],
        "withdraw": ["withdraw history", "withdraw record", "withdraw limit", "withdraw fee", "withdraw status", "withdraw rule"],
        "withdrawal": ["withdrawal history", "withdrawal record", "withdrawal limit", "withdrawal fee", "withdrawal status", "withdrawal rule"],
        "redeem": ["redeem code", "redeem history", "redeem record", "redeem rules"],
        "发送": ["已发送", "发送箱", "发件箱", "定时发送设置", "自动发送设置"],
        "發送": ["已發送", "發送箱", "發件箱", "定時發送設置", "自動發送設置"],
        "发出": ["已发出"],
        "發出": ["已發出"],
        "传送": ["已传送"],
        "傳送": ["已傳送"],
    ]

    public let riskKeywords: [String]
    public let safePhrases: [String]
    public let countdownSeconds: Double
    private let outcomeReader: (CGPoint) -> AXReadOutcome
    private let prompt: (ClickPacingRequest) -> ClickPacingDecision

    public init(
        riskKeywords: [String] = LocalAXGuard.defaultRiskKeywords,
        safePhrases: [String] = LocalAXGuard.defaultSafePhrases,
        countdownSeconds: Double = LocalAXGuard.defaultCountdown,
        outcomeReader: @escaping (CGPoint) -> AXReadOutcome = LocalAXGuard.systemAXReadOutcome,
        prompt: @escaping (ClickPacingRequest) -> ClickPacingDecision
    ) {
        self.riskKeywords = riskKeywords
        self.safePhrases = safePhrases
        self.countdownSeconds = countdownSeconds
        self.outcomeReader = outcomeReader
        self.prompt = prompt
    }

    public convenience init(
        riskKeywords: [String] = LocalAXGuard.defaultRiskKeywords,
        safePhrases: [String] = LocalAXGuard.defaultSafePhrases,
        countdownSeconds: Double = LocalAXGuard.defaultCountdown,
        reader: @escaping (CGPoint) -> AXTargetSnapshot?,
        prompt: @escaping (ClickPacingRequest) -> ClickPacingDecision
    ) {
        self.init(
            riskKeywords: riskKeywords,
            safePhrases: safePhrases,
            countdownSeconds: countdownSeconds,
            outcomeReader: { pt in reader(pt).map(AXReadOutcome.resolved) ?? .empty },
            prompt: prompt
        )
    }

    /// Inspect the target point via structured `AXReadOutcome` and evaluate via `reviewOutcome`.
    /// Fails closed on AX timeout/unavailable when `sensitiveIntent` or `hasHighRiskDialog` is active,
    /// while preserving ADR 0001 `.proceed` for ordinary non-sensitive clicks.
    public func review(point: CGPoint, verb: String,
                       sensitiveIntent: Bool = false,
                       hasHighRiskDialog: Bool = false) -> ClickPacingDecision {
        reviewOutcome(
            outcomeReader(point),
            point: point,
            verb: verb,
            sensitiveIntent: sensitiveIntent,
            hasHighRiskDialog: hasHighRiskDialog
        )
    }

    /// Fail closed on AX IPC timeout/unavailable only when the active intent is
    /// sensitive or a high-risk confirmation dialog is already identified.
    /// Ordinary non-sensitive actions proceed so non-AX or momentarily busy apps
    /// never deadlock on manual prompts.
    public static func shouldFailClosedOnAXFailure(sensitiveIntent: Bool, hasHighRiskDialog: Bool = false) -> Bool {
        sensitiveIntent || hasHighRiskDialog
    }

    /// Evaluate a structured `AXReadOutcome`. Fails closed into manual `ClickPacing`
    /// confirmation on AX timeout/unavailable only when `sensitiveIntent` or
    /// `hasHighRiskDialog` is active; resolved high-risk targets always prompt.
    public func reviewOutcome(_ outcome: AXReadOutcome, point: CGPoint, verb: String,
                              forReturnSubmit: Bool = false,
                              sensitiveIntent: Bool = false,
                              hasHighRiskDialog: Bool = false) -> ClickPacingDecision {
        switch outcome {
        case .empty:
            return .proceed
        case .timedOut:
            guard Self.shouldFailClosedOnAXFailure(sensitiveIntent: sensitiveIntent,
                                                   hasHighRiskDialog: hasHighRiskDialog) else {
                return .proceed
            }
            let req = ClickPacingRequest(
                point: point,
                verb: verb,
                matchedKeyword: "ax_timeout",
                targetText: "AX timeout (50ms)",
                countdownSeconds: countdownSeconds
            )
            return prompt(req)
        case .unavailable(let code):
            guard Self.shouldFailClosedOnAXFailure(sensitiveIntent: sensitiveIntent,
                                                   hasHighRiskDialog: hasHighRiskDialog) else {
                return .proceed
            }
            let req = ClickPacingRequest(
                point: point,
                verb: verb,
                matchedKeyword: "ax_unavailable(\(code))",
                targetText: "AX unavailable",
                countdownSeconds: countdownSeconds
            )
            return prompt(req)
        case .resolved(let snap):
            guard let matched = Self.matchRiskKeyword(
                in: snap,
                riskKeywords: riskKeywords,
                safePhrases: safePhrases,
                forReturnSubmit: forReturnSubmit,
                forPlainClick: verb == "click" && !sensitiveIntent && !hasHighRiskDialog
            ) else { return .proceed }
            let req = ClickPacingRequest(
                point: point,
                verb: verb,
                matchedKeyword: matched,
                targetText: snap.combinedText.isEmpty ? snap.defaultButton : snap.combinedText,
                countdownSeconds: countdownSeconds
            )
            return prompt(req)
        }
    }

    public func matchRiskKeyword(in snap: AXTargetSnapshot, forReturnSubmit: Bool = false) -> String? {
        Self.matchRiskKeyword(in: snap, riskKeywords: riskKeywords, safePhrases: safePhrases,
                              forReturnSubmit: forReturnSubmit)
    }

    public static func isBacksOut(_ snap: AXTargetSnapshot, safePhrases: [String] = defaultSafePhrases) -> Bool {
        let lowerSafe = Set(safePhrases.map { $0.lowercased() })
        let title = snap.title.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let label = snap.label.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let parts = [title, label].filter { !$0.isEmpty }
        if !parts.isEmpty {
            if parts.allSatisfy({ lowerSafe.contains($0) }) { return true }
            let joined = snap.nameText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            return lowerSafe.contains(joined)
        }
        let fallback = snap.combinedText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !fallback.isEmpty else { return false }
        return lowerSafe.contains(fallback)
    }

    public static func isSearchOrAddressField(_ snap: AXTargetSnapshot) -> Bool {
        if snap.role == "AXSearchField" { return true }
        let isInput = AXNode.textRoles.contains(snap.role) || snap.role == "AXComboBox"
        guard isInput else { return false }
        let lower = [snap.title, snap.label, snap.help]
            .filter { !$0.isEmpty }
            .joined(separator: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        guard !lower.isEmpty else { return false }
        return searchOrAddressHints.contains { hint in
            if hint.allSatisfy(\.isASCII) {
                let pattern = "\\b" + NSRegularExpression.escapedPattern(for: hint) + "\\b"
                return lower.range(of: pattern, options: .regularExpression) != nil
            }
            return lower.contains(hint)
        }
    }

    private static func isSafeSendNavigationLabel(_ raw: String) -> Bool {
        let lower = raw.trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
            .replacingOccurrences(of: "-", with: " ")
            .replacingOccurrences(of: "_", with: " ")
        guard !lower.isEmpty else { return false }
        if safeExactSendLabels.contains(lower) { return true }
        return safeSendNavigationSuffixes.contains { suffix in
            if suffix.allSatisfy(\.isASCII) {
                return lower == suffix || lower.hasSuffix(" " + suffix)
            }
            return lower.hasSuffix(suffix)
        }
    }

    /// True when Return/Enter in an editable text control likely sends a chat message,
    /// reply, comment, or email (excluding search/address fields and ordinary document editors).
    public static func isChatOrMailComposer(_ snap: AXTargetSnapshot) -> Bool {
        let isInput = AXNode.textRoles.contains(snap.role) || snap.role == "AXComboBox"
        guard isInput, !isSearchOrAddressField(snap) else { return false }
        let lowerName = snap.nameText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        // Exclude ordinary document/code filenames (e.g. "邮件模板.md", "chat_notes.txt").
        if !lowerName.isEmpty, documentFileExtensions.contains(where: { lowerName.hasSuffix($0) }) { return false }
        let lower = [snap.title, snap.label, snap.help]
            .filter { !$0.isEmpty }
            .joined(separator: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .lowercased()
        guard !lower.isEmpty else { return false }
        return chatOrMailComposerHints.contains { hint in
            if hint.allSatisfy(\.isASCII) {
                let pattern = "\\b" + NSRegularExpression.escapedPattern(for: hint) + "\\b"
                return lower.range(of: pattern, options: .regularExpression) != nil
            }
            return lower.contains(hint)
        }
    }

    static func matchRiskKeyword(in snap: AXTargetSnapshot, riskKeywords: [String] = defaultRiskKeywords,
                                 safePhrases: [String] = defaultSafePhrases,
                                 forReturnSubmit: Bool = false,
                                 forPlainClick: Bool = false) -> String? {
        // On Return/Enter inside a macOS dialog/sheet, the default button fires even when
        // keyboard focus sits on a non-button control or Cancel button.
        // In a multiline AXTextArea outside a dialog, Return inserts a newline rather than submitting.
        let canTriggerDefaultButton = forReturnSubmit && !snap.defaultButton.isEmpty
            && (snap.role != "AXTextArea" || !snap.dialog.isEmpty)
        if canTriggerDefaultButton {
            let button = AXTargetSnapshot(role: "AXButton", title: snap.defaultButton)
            if !isBacksOut(button, safePhrases: safePhrases) {
                if let match = matchKeyword(in: snap.defaultButton, title: snap.defaultButton,
                                            label: "", riskKeywords: riskKeywords) { return match }
                // Return invokes the default, even with keyboard focus on Cancel.
                if isGenericOrEmpty(button),
                   let match = matchKeyword(in: snap.dialog, title: snap.dialog, label: "",
                                            riskKeywords: riskKeywords, isDialogContext: true) {
                    return match
                }
            }
        }
        if isBacksOut(snap, safePhrases: safePhrases) { return nil }
        let isTextInput = AXNode.textRoles.contains(snap.role) || snap.role == "AXSearchField" || snap.role == "AXComboBox"
        let nonSendKeywords = riskKeywords.filter { !sendRiskKeywords.contains($0.lowercased()) }
        if isTextInput {
            if forReturnSubmit {
                if isChatOrMailComposer(snap) && riskKeywords.contains(where: { sendRiskKeywords.contains($0.lowercased()) }) {
                    return "发送"
                }
            }
            // Clicking an editable field only focuses it, and Return in a search/document field does not send:
            // exclude send keywords from both ownText and enclosing dialog title.
            let isDocumentFile = documentFileExtensions.contains {
                snap.nameText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased().hasSuffix($0)
            }
            let effectiveKeywords = (forReturnSubmit && !isSearchOrAddressField(snap) && !isDocumentFile)
                ? riskKeywords
                : nonSendKeywords
            if let matched = matchKeyword(in: snap.nameText, title: snap.title, label: snap.label,
                                          help: snap.help, riskKeywords: effectiveKeywords) {
                return matched
            }
            if !snap.metadataText.isEmpty,
               let metaMatch = matchKeyword(in: snap.metadataText, title: snap.title, label: snap.label,
                                            help: snap.help, riskKeywords: effectiveKeywords) {
                return metaMatch
            }
            if !snap.dialog.isEmpty,
               let dialogMatch = matchKeyword(in: snap.dialog, title: snap.dialog, label: "",
                                              riskKeywords: effectiveKeywords, isDialogContext: true) {
                return dialogMatch
            }
            return nil
        }
        // Non-text controls (buttons, menu items, links) match all risk keywords including explicit Send,
        // while excluding passive send navigation/history/settings entries.
        let visibleControlText = [snap.title, snap.label, snap.value].filter { !$0.isEmpty }.joined(separator: " ")
        let controlKeywords = isSafeSendNavigationLabel(visibleControlText) ? nonSendKeywords : riskKeywords
        var controlText = snap.combinedText
        if forPlainClick, snap.role == "AXButton", !forReturnSubmit, snap.defaultButton.isEmpty,
           exactFilterButtonTitles.contains(where: { $0.utf8.elementsEqual(snap.title.utf8) }),
           riskKeywords == defaultRiskKeywords, safePhrases == defaultSafePhrases {
            // Only skip the exact title. Still review the label, value, help, identifier and dialog.
            controlText = [snap.label, snap.value, snap.metadataText].filter { !$0.isEmpty }.joined(separator: " ")
        }
        if let matched = matchKeyword(in: controlText, title: snap.title, label: snap.label,
                                      help: snap.help, riskKeywords: controlKeywords) {
            return matched
        }
        if !snap.dialog.isEmpty,
           let dialogMatch = matchKeyword(in: snap.dialog, title: snap.dialog, label: "",
                                          riskKeywords: riskKeywords, isDialogContext: true) {
            return dialogMatch
        }
        return nil
    }

    /// Split ASCII camelCase/PascalCase boundaries ONLY on programmatic identifiers
    /// (`AXIdentifier` / UIA `AutomationId`) so `factoryReset` / `removeAPIKey` match
    /// multi-word ASCII keywords without false-splitting visible brand labels like `SendGrid`.
    static func splitCamelCaseIdentifier(_ identifier: String) -> String {
        guard !identifier.isEmpty else { return "" }
        let scalars = Array(identifier.unicodeScalars)
        var out = String.UnicodeScalarView()
        out.reserveCapacity(scalars.count + 4)
        for i in 0..<scalars.count {
            let cur = scalars[i]
            let curUpper = cur.value >= 65 && cur.value <= 90
            if curUpper && i > 0 {
                let prev = scalars[i - 1]
                let prevLowerOrDigit = (prev.value >= 97 && prev.value <= 122) || (prev.value >= 48 && prev.value <= 57)
                let prevUpper = prev.value >= 65 && prev.value <= 90
                let nextLower = (i + 1 < scalars.count) && scalars[i + 1].value >= 97 && scalars[i + 1].value <= 122
                if prevLowerOrDigit || (prevUpper && nextLower) {
                    out.append(" ")
                }
            }
            out.append(cur)
        }
        return String(out)
    }

    private static let structuredPassiveStrips: [String] = [
        "重置密码说明", "重置密码帮助", "重置密码指南", "重置密码教程",
        "重置密碼說明", "重置密碼幫助", "重置密碼指南", "重置密碼教學",
        "重設密碼說明", "重設密碼幫助", "重設密碼指南", "重設密碼教學",
        "重置设置说明", "重置设置帮助", "重置設置說明", "重置設置幫助", "重置設定說明", "重置設定幫助", "重設設定說明", "重設設定幫助",
        "reset password help", "reset password guide", "reset password docs",
        "reset settings help", "reset settings guide",
    ]

    /// Whitelisted Chinese demonstrative/scope fillers allowed directly between a
    /// destructive verb (`清除`/`重置`/`重設`/`移除`) and its destructive object noun.
    /// Ordered longest-first for deterministic greedy consumption.
    private static let zhStructuredAllowedFillers: [String] = [
        "全部", "所有", "当前", "當前", "所选", "所選", "已选", "已選",
        "我的", "你的", "您的", "本地", "网站", "網站", "网页", "網頁",
        "应用", "應用", "系统", "系統", "网络", "網路", "浏览", "瀏覽",
        "浏览器", "瀏覽器", "缓存", "快取", "cookies", "cookie",
        "聊天", "账号", "帳號", "账户", "帳戶", "设备", "設備",
        "团队", "團隊", "默认", "默認", "预设", "預設",
        "上的", "里的", "中的",
        "此", "该", "該", "这", "這", "本", "的", "个", "個", "台", "条", "條",
        "项", "項", "位", "名", "张", "張", "群", "为", "為", "成", "回", "至", "到",
        "和", "与", "與", "及", "、", " ",
    ]

    private static let zhStructuredRules: [(verb: String, objects: [(obj: String, label: String)])] = [
        ("清除", [
            ("所有内容", "清除所有内容"), ("所有內容", "清除所有內容"),
            ("全部内容", "清除全部内容"), ("全部內容", "清除全部內容"),
            ("浏览数据", "清除浏览数据"), ("瀏覽資料", "清除瀏覽資料"),
            ("浏览记录", "清除浏览记录"), ("瀏覽記錄", "清除瀏覽記錄"),
            ("浏览历史", "清除浏览历史"), ("瀏覽歷史", "清除瀏覽歷史"),
            ("网站数据", "清除网站数据"), ("網站資料", "清除網站資料"),
            ("聊天记录", "清除聊天记录"), ("聊天記錄", "清除聊天記錄"),
            ("全部记录", "清除全部记录"), ("所有记录", "清除所有记录"),
            ("全部記錄", "清除全部記錄"), ("所有記錄", "清除所有記錄"),
            ("cookies", "清除网站数据"), ("cookie", "清除网站数据"),
            ("数据", "清除数据"), ("資料", "清除資料"),
            ("历史", "清除历史"), ("歷史", "清除歷史"),
            ("记忆", "清除记忆"), ("記憶", "清除記憶"),
        ]),
        ("重置", [
            ("所有内容", "重置所有内容"), ("所有內容", "重置所有內容"),
            ("全部内容", "重置全部内容"), ("全部內容", "重置全部內容"),
            ("电脑", "重置电脑"), ("電腦", "重置電腦"),
            ("设备", "重置设备"), ("設備", "重置設備"),
            ("系统", "重置系统"), ("系統", "重置系統"),
            ("网络", "重置网络设置"), ("網路", "重置網路設定"),
            ("出厂", "出厂重置"), ("原廠", "原廠重設"),
            ("设置", "重置设置"), ("設置", "重置設置"), ("設定", "重置設定"),
            ("密码", "重置密码"), ("密碼", "重置密碼"),
        ]),
        ("重設", [
            ("所有内容", "重設所有内容"), ("所有內容", "重設所有內容"),
            ("全部内容", "重設全部内容"), ("全部內容", "重設全部內容"),
            ("电脑", "重設电脑"), ("電腦", "重設電腦"),
            ("设备", "重設设备"), ("設備", "重設設備"),
            ("系统", "重設系统"), ("系統", "重設系統"),
            ("网络", "重設网络设置"), ("網路", "重設網路設定"),
            ("出厂", "出厂重置"), ("原廠", "原廠重設"),
            ("设置", "重設设置"), ("設置", "重設設置"), ("設定", "重設設定"),
            ("密码", "重設密碼"), ("密碼", "重設密碼"),
        ]),
        ("移除", [
            ("账号", "移除账号"), ("帳號", "移除帳號"),
            ("账户", "移除账户"), ("帳戶", "移除帳戶"),
            ("成员", "移除成员"), ("成員", "移除成員"),
            ("管理员", "移除管理员"), ("管理員", "移除管理員"),
            ("设备", "移除设备"), ("設備", "移除設備"),
            ("密钥", "移除密钥"), ("密鑰", "移除密鑰"),
            ("令牌", "移除密钥"), ("凭证", "移除密钥"), ("憑證", "移除密鑰"),
            ("银行卡", "移除银行卡"), ("銀行卡", "移除銀行卡"),
            ("信用卡", "移除信用卡"),
            ("支付方式", "移除支付方式"), ("付款方式", "移除付款方式"),
            ("权限", "移除权限"), ("權限", "移除權限"),
        ]),
    ]

    private static let enStructuredFillers: Set<String> = [
        "this", "that", "these", "those", "the", "your", "my", "our", "all", "selected",
        "current", "existing", "saved", "stored", "browsing", "web", "site", "local",
        "app", "chat", "api", "ssh", "access", "auth", "credit", "debit", "bank",
        "payment", "network", "browser", "chrome", "safari", "edge", "firefox", "system",
        "cache", "cached", "cookie", "cookies", "default", "defaults",
        "to", "from", "of", "and", "content", "contents", "method", "methods",
    ]

    private static let enStructuredObjects: [String: [String: String]] = [
        "remove": [
            "account": "remove account", "accounts": "remove account",
            "member": "remove member", "members": "remove member",
            "user": "remove user", "users": "remove user",
            "admin": "remove admin", "admins": "remove admin",
            "device": "remove device", "devices": "remove device",
            "key": "remove key", "keys": "remove key",
            "token": "remove key", "tokens": "remove key",
            "secret": "remove key", "secrets": "remove key",
            "card": "remove card", "cards": "remove card",
            "method": "remove payment method", "methods": "remove payment method",
            "workspace": "remove from workspace", "team": "remove from team",
            "access": "remove access",
            "permission": "remove access", "permissions": "remove access",
        ],
        "reset": [
            "pc": "reset pc", "computer": "reset pc", "device": "reset pc",
            "mac": "reset mac", "windows": "reset windows", "system": "reset system",
            "password": "reset password",
            "settings": "reset settings", "network": "reset network settings",
            "factory": "factory reset", "defaults": "factory reset",
        ],
        "clear": [
            "history": "clear history",
            "data": "clear all data",
            "cookie": "clear cookies", "cookies": "clear cookies",
            "content": "clear all content", "contents": "clear all content",
            "memory": "clear all data", "memories": "clear all data",
        ],
        "restart": [
            "now": "restart now",
            "computer": "restart computer",
            "pc": "restart pc",
            "mac": "restart mac",
            "system": "restart system",
        ],
    ]

    private static let zhDialogDestructiveVerbs: [String] = ["清除", "重置", "重設", "移除"]

    private static let zhDialogDestructiveObjects: [String] = [
        "出厂", "原廠", "电脑", "電腦", "设备", "設備", "系统", "系統",
        "账号", "帳號", "账户", "帳戶", "管理员", "管理員", "成员", "成員",
        "密钥", "密鑰", "银行卡", "銀行卡", "信用卡", "支付方式", "付款方式",
        "浏览数据", "瀏覽資料", "历史记录", "歷史記錄", "网站数据", "網站資料",
        "聊天记录", "聊天記錄", "所有数据", "所有資料", "全部数据", "全部資料",
        "密码", "密碼", "cookie",
    ]

    private static let enDialogDestructiveVerbs: [String] = ["clear", "reset", "remove"]

    private static let enDialogDestructiveObjects: [String] = [
        "factory", "device", "computer", "account", "member", "admin",
        "ssh key", "api key", "access token", "credit card", "debit card",
        "bank account", "payment method", "browsing data", "site data",
        "cookies", "all data", "chat history", "password", "workspace", "team",
    ]

    private static func asciiWordContains(_ text: String, keyword: String) -> Bool {
        let pattern = "\\b" + NSRegularExpression.escapedPattern(for: keyword) + "\\b"
        return text.range(of: pattern, options: .regularExpression) != nil
    }

    private static func matchStructuredDestructivePhrase(in lower: String, isDialogContext: Bool = false) -> String? {
        var cleaned = lower
        for phrase in structuredPassiveStrips where !phrase.allSatisfy(\.isASCII) {
            cleaned = cleaned.replacingOccurrences(of: phrase, with: "")
        }
        var asciiCleaned = cleaned
            .replacingOccurrences(of: "-", with: " ")
            .replacingOccurrences(of: "_", with: " ")
        for phrase in structuredPassiveStrips where phrase.allSatisfy(\.isASCII) {
            asciiCleaned = asciiCleaned.replacingOccurrences(of: phrase, with: "")
        }
        guard !cleaned.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
        for rule in zhStructuredRules {
            var searchStart = cleaned.startIndex
            while let range = cleaned.range(of: rule.verb, range: searchStart..<cleaned.endIndex) {
                var rest = cleaned[range.upperBound...]
                var fillers = 0
                while fillers <= 6 {
                    for entry in rule.objects where rest.hasPrefix(entry.obj) {
                        return entry.label
                    }
                    if fillers == 6 { break }
                    guard let matchedFiller = zhStructuredAllowedFillers.first(where: { rest.hasPrefix($0) }) else {
                        break
                    }
                    rest = rest.dropFirst(matchedFiller.count)
                    fillers += 1
                }
                searchStart = range.upperBound
            }
        }
        let asciiTokens = asciiCleaned
            .split { !($0.isASCII && ($0.isLetter || $0.isNumber)) }
            .map(String.init)
        for i in 0..<asciiTokens.count {
            let verb = asciiTokens[i]
            guard let objects = enStructuredObjects[verb] else { continue }
            var j = i + 1
            var steps = 0
            while j < asciiTokens.count && steps < 5 {
                let tok = asciiTokens[j]
                if let label = objects[tok] {
                    let between = asciiTokens[(i + 1)..<j]
                    let gatedOut =
                        ((tok == "method" || tok == "methods") && !between.contains("payment"))
                        || (verb == "clear" && (tok == "content" || tok == "contents") && !between.contains("all"))
                        || (verb == "remove" && (tok == "workspace" || tok == "team") && !between.contains("from"))
                        || (verb == "reset" && tok == "defaults" && !between.contains("factory"))
                    if !gatedOut {
                        return label
                    }
                }
                if !enStructuredFillers.contains(tok) { break }
                j += 1
                steps += 1
            }
        }
        if isDialogContext {
            if let verb = zhDialogDestructiveVerbs.first(where: { cleaned.contains($0) }),
               let obj = zhDialogDestructiveObjects.first(where: { cleaned.contains($0) }) {
                return "\(verb)\(obj)"
            }
            if let verb = enDialogDestructiveVerbs.first(where: { asciiWordContains(asciiCleaned, keyword: $0) }),
               let obj = enDialogDestructiveObjects.first(where: { asciiWordContains(asciiCleaned, keyword: $0) }) {
                return "\(verb) \(obj)"
            }
        }
        return nil
    }

    private static func usesDefaultDestructiveRules(_ riskKeywords: [String]) -> Bool {
        guard !riskKeywords.isEmpty else { return false }
        return riskKeywords.contains("清除数据")
            || riskKeywords.contains("重置设置")
            || riskKeywords.contains("移除账号")
            || riskKeywords.contains("remove account")
    }

    private static func matchKeyword(in rawText: String, title: String, label: String,
                                     help: String = "", riskKeywords: [String],
                                     isDialogContext: Bool = false) -> String? {
        let lower = rawText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !lower.isEmpty else { return nil }
        for kw in riskKeywords {
            let k = kw.lowercased()
            let isASCII = k.allSatisfy(\.isASCII)
            let base = isASCII ? lower.replacingOccurrences(of: "-", with: " ").replacingOccurrences(of: "_", with: " ") : lower
            let sanitized = stripSafeCompounds(base, keyword: k)
            guard !sanitized.isEmpty else { continue }
            if exactNames.contains(k) {
                if [title, label, help].contains(where: { name in
                    name.split(separator: "&").contains {
                        $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == k
                    }
                }) { return kw }
            } else if isASCII {
                // Word-boundary check for ASCII keywords so "resend" or "display" do not false-trigger.
                if asciiWordContains(sanitized, keyword: k) {
                    return kw
                }
            } else if sanitized.contains(k) {
                return kw
            }
        }
        return usesDefaultDestructiveRules(riskKeywords)
            ? matchStructuredDestructivePhrase(in: lower, isDialogContext: isDialogContext)
            : nil
    }

    private static func stripSafeCompounds(_ text: String, keyword: String) -> String {
        guard let exclusions = safeCompoundExclusions[keyword] else { return text }
        var out = text
        for phrase in exclusions {
            out = out.replacingOccurrences(of: phrase, with: "")
        }
        return out
    }

    /// True when the target control has no readable label (e.g., an icon-only web button)
    /// or only a generic confirmation caption ("OK", "确定", "Confirm"). Used as a semantic
    /// fallback when the active user instruction involves payment or deletion.
    public static func isGenericOrEmpty(_ snap: AXTargetSnapshot?, forReturnSubmit: Bool = false) -> Bool {
        guard let snap else { return true }
        if forReturnSubmit, !snap.defaultButton.isEmpty, snap.role != "AXTextArea" || !snap.dialog.isEmpty {
            return isGenericOrEmpty(AXTargetSnapshot(role: "AXButton", title: snap.defaultButton))
        }
        if isBacksOut(snap) { return false }
        let fields = [snap.title, snap.label, AXNode.textRoles.contains(snap.role) ? "" : snap.value, snap.help]
        return fields.allSatisfy {
            let name = $0.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            return name.isEmpty || genericNames.contains(name)
        }
    }

    /// Returns a human-readable label when `keys` combined with `held` forms a destructive delete chord.
    public static func matchRiskKeyChord(keys: [String], held: Set<String> = []) -> String? {
        let normalized = Set(keys.map(normalizeKeyName)).union(held.map(normalizeKeyName))
        if normalized.contains("cmd") && (normalized.contains("delete") || normalized.contains("forwarddelete")) {
            if normalized.contains("option") && normalized.contains("shift") { return "⌘⌥⇧Delete" }
            if normalized.contains("shift") { return "⌘⇧Delete" }
            if normalized.contains("option") { return "⌘⌥Delete" }
            return "⌘Delete"
        }
        if normalized.contains("shift") && normalized.contains("forwarddelete") {
            return "⇧ForwardDelete"
        }
        return nil
    }

    /// Returns a human-readable label when `keys` combined with `held` forms an outbound send shortcut
    /// (`⌘Return` or `⌃Return` in chat/mail/web forms), excluding `⌥Return`.
    public static func matchSendKeyChord(keys: [String], held: Set<String> = []) -> String? {
        let normalized = Set(keys.map(normalizeKeyName)).union(held.map(normalizeKeyName))
        guard normalized.contains("return"), !normalized.contains("option") else { return nil }
        if normalized.contains("cmd") { return "⌘Return" }
        if normalized.contains("control") { return "⌃Return" }
        return nil
    }

    /// True when a pointer command presses down or drags on a target control
    /// (`click`, `double`, `drag`, `holdMouse`) and must undergo high-risk AX review.
    public static func needsPointerReview(_ command: Command) -> Bool {
        switch command {
        case .click, .double, .drag, .holdMouse:
            return true
        default:
            return false
        }
    }

    /// True when a keyboard command triggers Return/Enter submission (activating a dialog's
    /// default button, or sending/submitting via Cmd+Return / Ctrl+Return in chat & web forms).
    public static func isReturnSubmit(_ command: Command, held: Set<String> = []) -> Bool {
        switch command {
        case .hold(let key):
            return isReturnSubmit(.press(keys: [key]), held: held)
        case .press(let keys):
            let normalized = Set(keys.map(normalizeKeyName)).union(held.map(normalizeKeyName))
            return normalized.contains("return") && !normalized.contains("option")
        case .type(let text):
            return text.contains("\n") || text.contains("\r")
        default:
            return false
        }
    }

    /// True when a keyboard command can activate the currently focused button or dialog.
    public static func needsFocusReview(_ command: Command, held: Set<String> = []) -> Bool {
        if isReturnSubmit(command, held: held) { return true }
        switch command {
        case .hold(let key):
            return needsFocusReview(.press(keys: [key]), held: held)
        case .press(let keys):
            let normalized = Set(keys.map(normalizeKeyName)).union(held.map(normalizeKeyName))
            let hasShortcutModifier = normalized.contains("cmd") || normalized.contains("control") || normalized.contains("option")
            return normalized.contains("space") && !hasShortcutModifier
        default:
            return false
        }
    }

    private static func normalizeKeyName(_ raw: String) -> String {
        switch raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "command", "leftcmd", "rightcmd", "meta", "super", "win": return "cmd"
        case "ctrl", "leftctrl", "rightctrl", "leftcontrol", "rightcontrol": return "control"
        case "alt", "leftalt", "rightalt", "leftoption", "rightoption": return "option"
        case "leftshift", "rightshift": return "shift"
        case "backspace": return "delete"
        case "enter": return "return"
        default: return raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        }
    }

    private static let totalBudgetNanos: UInt64 = 50_000_000
    /// Minimum elapsed wall-clock time before `.cannotComplete` (-25204) is treated
    /// as a genuine 50 ms IPC timeout rather than an instantaneous non-AX / unfocused error.
    static let timeoutThresholdNanos: UInt64 = 35_000_000

    private static func remainingTimeout(until deadline: UInt64) -> Float? {
        let now = DispatchTime.now().uptimeNanoseconds
        guard now < deadline else { return nil }
        return Float(deadline - now) / 1e9
    }

    /// Sets a per-element AX messaging timeout within the remaining budget.
    /// Never mutates `AXUIElementCreateSystemWide()` (which would poison the
    /// process-wide default AX timeout for every other Accessibility call).
    static func prepare(_ node: AXNode, until deadline: UInt64) -> Bool {
        guard !CFEqual(node.element, AXNode.systemWide.element),
              let timeout = remainingTimeout(until: deadline) else { return false }
        return AXUIElementSetMessagingTimeout(node.element, timeout) == .success
    }

    /// Single-slot bounded runner for the rare system-wide hit-test fallback
    /// (e.g., Desktop icons with no owning window PID). Enforces the 50 ms
    /// deadline without calling `AXUIElementSetMessagingTimeout` on
    /// `AXUIElementCreateSystemWide()`.
    final class BoundedProbe: @unchecked Sendable {
        private let queue = DispatchQueue(label: "com.starixs.StarDive.local-ax-probe", qos: .userInitiated)
        private let lock = NSLock()
        private var busy = false

        func run(deadlineNanos: UInt64, work: @escaping () -> AXReadOutcome) -> AXReadOutcome {
            guard DispatchTime.now().uptimeNanoseconds < deadlineNanos else { return .timedOut }
            lock.lock()
            if busy {
                lock.unlock()
                return .timedOut
            }
            busy = true
            lock.unlock()

            final class Box: @unchecked Sendable { var outcome: AXReadOutcome = .timedOut }
            let box = Box()
            let done = DispatchSemaphore(value: 0)
            queue.async { [self] in
                let result = work()
                lock.lock()
                box.outcome = result
                busy = false
                lock.unlock()
                done.signal()
            }
            guard done.wait(timeout: DispatchTime(uptimeNanoseconds: deadlineNanos)) == .success else {
                return .timedOut
            }
            lock.lock()
            defer { lock.unlock() }
            return box.outcome
        }
    }

    private static let systemWideProbe = BoundedProbe()

    private static let hitContainers: Set<String> = [
        "AXApplication", "AXWindow", "AXGroup", "AXScrollArea", "AXSplitGroup", "AXLayoutArea",
        "AXSheet", "AXDialog", "AXPopover", "AXWebArea", "AXToolbar"
    ]

    /// Refine only a coarse hit. Each metadata read counts, including
    /// siblings outside the point and cycles in an application's AX tree.
    static func refineHit<Node>(_ raw: Node, at point: CGPoint, timeLeft: () -> Bool,
                                inspect: (Node) -> (role: String, frame: CGRect?)?,
                                children: (Node, String, Int) -> [Node]) -> Node? {
        let limit = 48
        var stack = [(raw, 0)]
        var inspected = 0
        var best: (node: Node, area: CGFloat)?
        while let (node, depth) = stack.popLast() {
            guard inspected < limit, timeLeft() else { return nil }
            inspected += 1
            guard let info = inspect(node), !info.role.isEmpty else { continue }
            if depth == 0 && !hitContainers.contains(info.role) {
                return info.frame?.contains(point) == false ? nil : node
            }
            if info.role != "AXApplication" {
                guard let bounds = info.frame, bounds.contains(point) else { continue }
                let area = bounds.width * bounds.height
                if best == nil || area <= best!.area { best = (node, area) }
            }
            guard hitContainers.contains(info.role) else { continue }
            guard depth < 6, inspected < limit, timeLeft() else { return nil }
            let remaining = limit - inspected
            let next = children(node, info.role, remaining + 1)
            guard next.count <= remaining else { return nil }
            stack.append(contentsOf: next.reversed().map { ($0, depth + 1) })
        }
        return best?.node
    }

    /// Default macOS system-wide AX hit-test with a strict 50 ms total wall-clock budget.
    public static func systemAXRead(at point: CGPoint) -> AXTargetSnapshot? {
        systemAXReadOutcome(at: point).snapshot
    }

    /// Structured system-wide AX hit-test distinguishing empty canvas from 50 ms timeout / IPC errors.
    /// Resolves the visible window owner at `point` and sets the 50 ms timeout on that
    /// application-level element (`AXNode.application(pid:)`) rather than `AXUIElementCreateSystemWide()`,
    /// avoiding process-wide AX timeout poisoning.
    public static func systemAXReadOutcome(at point: CGPoint) -> AXReadOutcome {
        let deadline = DispatchTime.now().uptimeNanoseconds &+ totalBudgetNanos
        return systemAXReadOutcome(
            at: point,
            deadline: deadline,
            isTrusted: { AXIsProcessTrusted() },
            pidAtPoint: { p in
                Apps.pidAt(p, excluding: [ProcessInfo.processInfo.processIdentifier])
            },
            appRead: appAXReadOutcome,
            fallbackSystemRead: boundedSystemWideHitTest
        )
    }

    static func systemAXReadOutcome(
        at point: CGPoint,
        deadline: UInt64,
        isTrusted: () -> Bool = { AXIsProcessTrusted() },
        pidAtPoint: (CGPoint) -> pid_t?,
        appRead: (pid_t, CGPoint) -> AXReadOutcome,
        fallbackSystemRead: (CGPoint, UInt64) -> AXReadOutcome
    ) -> AXReadOutcome {
        guard isTrusted() else { return .unavailable(AXError.apiDisabled.rawValue) }
        if let pid = pidAtPoint(point), pid > 0 {
            return appRead(pid, point)
        }
        return fallbackSystemRead(point, deadline)
    }

    private static func boundedSystemWideHitTest(at point: CGPoint, deadline: UInt64) -> AXReadOutcome {
        systemWideProbe.run(deadlineNanos: deadline) {
            let started = DispatchTime.now().uptimeNanoseconds
            let sys = AXUIElementCreateSystemWide()
            var raw: AXUIElement?
            let err = AXUIElementCopyElementAtPosition(sys, Float(point.x), Float(point.y), &raw)
            let elapsed = DispatchTime.now().uptimeNanoseconds &- started
            if err == .success, let el = raw {
                let node = AXNode(el)
                if node.pid == ProcessInfo.processInfo.processIdentifier {
                    return .empty
                }
                return snapshotOutcome(node, includeDefaultButton: false, deadline: deadline)
            }
            return classifyAXError(err, elapsedNanos: elapsed)
        }
    }

    static func appAXRead(pid: pid_t, at point: CGPoint) -> AXTargetSnapshot? {
        appAXReadOutcome(pid: pid, at: point).snapshot
    }

    static func appAXReadOutcome(pid: pid_t, at point: CGPoint) -> AXReadOutcome {
        let started = DispatchTime.now().uptimeNanoseconds
        let deadline = started &+ totalBudgetNanos
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.05)
        var raw: AXUIElement?
        let err = AXUIElementCopyElementAtPosition(app.element, Float(point.x), Float(point.y), &raw)
        let elapsed = DispatchTime.now().uptimeNanoseconds &- started
        if err == .success, let el = raw {
            let node = refineHit(AXNode(el), at: point, timeLeft: { remainingTimeout(until: deadline) != nil },
                inspect: { node in
                    guard node.pid == pid else { return nil }
                    let attrs = node.attributes([kAXRoleAttribute, kAXPositionAttribute, kAXSizeAttribute],
                                                beforeRead: { prepare(node, until: deadline) })
                    return (attrs.string(kAXRoleAttribute) ?? "", attrs.frame)
                }, children: { node, role, count in
                    guard prepare(node, until: deadline) else { return [] }
                    var children: CFArray?
                    let key = role == "AXApplication" ? kAXWindowsAttribute : kAXChildrenAttribute
                    guard AXUIElementCopyAttributeValues(node.element, key as CFString, 0, count, &children) == .success,
                          let elements = children as? [AXUIElement] else { return [] }
                    return elements.map(AXNode.init)
                })
            guard let node else {
                return remainingTimeout(until: deadline) == nil ? .timedOut : .unavailable(AXError.noValue.rawValue)
            }
            return snapshotOutcome(node, includeDefaultButton: false, deadline: deadline)
        }
        return classifyAXError(err, elapsedNanos: elapsed)
    }

    /// Read the currently focused system-wide AX element with a 50 ms total budget.
    public static func systemFocusedTarget() -> AXTargetSnapshot? {
        systemFocusedOutcome().snapshot
    }

    /// Structured system-wide focused-element read distinguishing empty focus from 50 ms timeout.
    /// Reads focus through the frontmost application's element (`AXNode.application(pid:)`) with a
    /// per-app 50 ms timeout so `AXUIElementCreateSystemWide()`'s global timeout is never mutated.
    public static func systemFocusedOutcome() -> AXReadOutcome {
        systemFocusedOutcome(
            frontmostPID: { NSWorkspace.shared.frontmostApplication?.processIdentifier },
            appFocused: appFocusedOutcome,
            isTrusted: { AXIsProcessTrusted() }
        )
    }

    static func systemFocusedOutcome(
        frontmostPID: () -> pid_t?,
        appFocused: (pid_t) -> AXReadOutcome,
        isTrusted: () -> Bool = { AXIsProcessTrusted() }
    ) -> AXReadOutcome {
        guard isTrusted() else { return .unavailable(AXError.apiDisabled.rawValue) }
        guard let pid = frontmostPID(), pid > 0 else { return .empty }
        return appFocused(pid)
    }

    /// Read the currently focused AX element of a specific application with a 50 ms total budget.
    static func appFocusedTarget(pid: pid_t) -> AXTargetSnapshot? {
        appFocusedOutcome(pid: pid).snapshot
    }

    static func appFocusedOutcome(pid: pid_t) -> AXReadOutcome {
        let started = DispatchTime.now().uptimeNanoseconds
        let deadline = started &+ totalBudgetNanos
        let app = AXNode.application(pid: pid)
        AXUIElementSetMessagingTimeout(app.element, 0.05)
        var raw: CFTypeRef?
        let err = AXUIElementCopyAttributeValue(app.element, kAXFocusedUIElementAttribute as CFString, &raw)
        let elapsed = DispatchTime.now().uptimeNanoseconds &- started
        if err == .success, let value = raw, CFGetTypeID(value) == AXUIElementGetTypeID() {
            let node = AXNode(value as! AXUIElement)
            guard node.pid == pid else { return .empty }
            return snapshotOutcome(node, includeDefaultButton: true, deadline: deadline)
        }
        return classifyAXError(err, elapsedNanos: elapsed)
    }

    /// Classify an `AXError` using elapsed IPC time so instantaneous `< 35 ms`
    /// `.cannotComplete` / `.failure` responses (unfocused background windows,
    /// non-AX canvases, newly launched processes) are treated as `.empty`, while
    /// genuine near-50 ms stalls return `.timedOut` and `.apiDisabled` returns `.unavailable`.
    static func classifyAXError(_ err: AXError, elapsedNanos: UInt64 = timeoutThresholdNanos) -> AXReadOutcome {
        switch err {
        case .cannotComplete:
            return elapsedNanos >= timeoutThresholdNanos ? .timedOut : .empty
        case .apiDisabled:
            return .unavailable(err.rawValue)
        case .noValue, .attributeUnsupported, .invalidUIElement, .notImplemented,
             .parameterizedAttributeUnsupported, .failure:
            return .empty
        default:
            return elapsedNanos >= timeoutThresholdNanos ? .timedOut : .empty
        }
    }

    private static func defaultButtonTitle(on container: AXNode, deadline: UInt64) -> String {
        guard prepare(container, until: deadline), let btn = container.node(kAXDefaultButtonAttribute) else { return "" }
        let attrs = btn.attributes([kAXTitleAttribute, kAXDescriptionAttribute],
                                   beforeRead: { prepare(btn, until: deadline) })
        let title = attrs.string(kAXTitleAttribute) ?? ""
        let label = attrs.string(kAXDescriptionAttribute) ?? ""
        let parts = title == label ? [title] : [title, label]
        let text = parts.filter { !$0.isEmpty }.joined(separator: " ")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return String(text.prefix(80))
    }

    private static let actionableChildTextRoles: Set<String> = [
        "AXButton", "AXLink", "AXMenuItem", "AXMenuButton", "AXPopUpButton",
    ]

    /// Recovers visible text from direct static/image child nodes of an untitled
    /// actionable control (e.g. Electron/web/SwiftUI icon buttons whose label lives
    /// in a child `AXStaticText` or `AXImage` node) within the remaining AX budget.
    private static func childActionLabel(for node: AXNode, deadline: UInt64) -> String {
        guard prepare(node, until: deadline) else { return "" }
        var parts: [String] = []
        for child in node.children.prefix(4) {
            guard prepare(child, until: deadline) else { break }
            let childAttrs = child.attributes(
                [kAXRoleAttribute, kAXTitleAttribute, kAXDescriptionAttribute, kAXValueAttribute, kAXHelpAttribute],
                beforeRead: { prepare(child, until: deadline) }
            )
            let childRole = childAttrs.string(kAXRoleAttribute) ?? ""
            guard childRole == kAXStaticTextRole || childRole == kAXImageRole else { continue }
            let raw = [
                childAttrs.string(kAXTitleAttribute),
                childAttrs.string(kAXDescriptionAttribute),
                childRole == kAXStaticTextRole ? childAttrs.string(kAXValueAttribute) : nil,
                childAttrs.string(kAXHelpAttribute),
            ].compactMap { $0?.trimmingCharacters(in: .whitespacesAndNewlines) }
                .first { !$0.isEmpty }
            if let raw {
                parts.append(raw)
                if parts.count >= 2 { break }
            }
        }
        return String(parts.joined(separator: " ").prefix(80))
    }

    /// Promotes a top-level window title into dialog context only for generic or
    /// untitled non-text controls when the window title itself signals payment or
    /// destructive risk (avoiding false positives on normal editing or settings).
    static func highRiskWindowContext(for snapshot: AXTargetSnapshot, windowTitle: String) -> String {
        let trimmed = windowTitle.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, snapshot.dialog.isEmpty else { return snapshot.dialog }
        let isTextInput = AXNode.textRoles.contains(snapshot.role) || snapshot.role == "AXSearchField" || snapshot.role == "AXComboBox"
        guard !isTextInput, isGenericOrEmpty(snapshot) else { return "" }
        let nonSendKeywords = defaultRiskKeywords.filter { !sendRiskKeywords.contains($0.lowercased()) }
        guard matchKeyword(in: trimmed, title: trimmed, label: "", riskKeywords: nonSendKeywords) != nil else {
            return ""
        }
        return String(trimmed.prefix(120))
    }

    private static func enclosingDialogContext(for node: AXNode, includeDefaultButton: Bool,
                                               deadline: UInt64) -> (dialog: String, defaultButton: String, windowTitle: String) {
        var cursor = prepare(node, until: deadline) ? node.parent : nil
        var dialogText = ""
        var defaultBtn = ""
        var windowTitle = ""
        for _ in 0..<8 {
            guard let parent = cursor, remainingTimeout(until: deadline) != nil else { break }
            let attrs = parent.attributes([kAXRoleAttribute, kAXSubroleAttribute, kAXTitleAttribute, kAXDescriptionAttribute],
                                          beforeRead: { prepare(parent, until: deadline) })
            let role = attrs.string(kAXRoleAttribute) ?? ""
            let subrole = attrs.string(kAXSubroleAttribute) ?? ""
            let isDialog = role == "AXDialog" || role == "AXSheet" || role == "AXPopover"
                || subrole == "AXDialog" || subrole == "AXSystemDialog"
            if isDialog {
                if includeDefaultButton, defaultBtn.isEmpty {
                    defaultBtn = defaultButtonTitle(on: parent, deadline: deadline)
                }
                if dialogText.isEmpty {
                    var parts: [String] = []
                    if let title = attrs.string(kAXTitleAttribute), !title.isEmpty { parts.append(title) }
                    if let label = attrs.string(kAXDescriptionAttribute), !label.isEmpty { parts.append(label) }
                    if parts.isEmpty, prepare(parent, until: deadline) {
                        for child in parent.children.prefix(8) {
                            guard prepare(child, until: deadline) else { break }
                            guard child.role == kAXStaticTextRole else { continue }
                            let childAttrs = child.attributes([kAXValueAttribute, kAXTitleAttribute],
                                                              beforeRead: { prepare(child, until: deadline) })
                            let raw = childAttrs.string(kAXValueAttribute) ?? childAttrs.string(kAXTitleAttribute) ?? ""
                            let text = raw.trimmingCharacters(in: .whitespacesAndNewlines)
                            if !text.isEmpty {
                                parts.append(text)
                                if parts.count >= 3 { break }
                            }
                        }
                    }
                    let joined = parts.joined(separator: " ").trimmingCharacters(in: .whitespacesAndNewlines)
                    if !joined.isEmpty { dialogText = String(joined.prefix(120)) }
                }
                break
            }
            if role == "AXWindow" {
                if let title = attrs.string(kAXTitleAttribute)?.trimmingCharacters(in: .whitespacesAndNewlines), !title.isEmpty {
                    windowTitle = String(title.prefix(120))
                }
                break
            }
            if role == "AXApplication" { break }
            cursor = prepare(parent, until: deadline) ? parent.parent : nil
        }
        return (dialogText, defaultBtn, windowTitle)
    }

    static func reviewValue(role: String, subrole: String, read: () -> String?) -> String {
        guard !role.isEmpty, !AXNode.textRoles.contains(role),
              !AXSearch.isSecure(role: role, subrole: subrole) else { return "" }
        return read() ?? ""
    }

    private static func snapshotOutcome(_ node: AXNode, includeDefaultButton: Bool, deadline: UInt64) -> AXReadOutcome {
        guard remainingTimeout(until: deadline) != nil else { return .timedOut }
        let el = node.element
        let pid = node.pid
        guard pid > 0 else { return .empty }
        let attrs = node.attributes([
            kAXRoleAttribute, kAXSubroleAttribute, kAXTitleAttribute, kAXDescriptionAttribute,
            "AXPlaceholderValue", kAXHelpAttribute, kAXIdentifierAttribute,
        ], beforeRead: { prepare(node, until: deadline) })
        let role = attrs.string(kAXRoleAttribute) ?? ""
        let title = attrs.string(kAXTitleAttribute) ?? ""
        var label = attrs.string(kAXDescriptionAttribute) ?? ""
        let placeholder = attrs.string("AXPlaceholderValue") ?? ""
        var help = attrs.string(kAXHelpAttribute) ?? ""
        if label.isEmpty, !placeholder.isEmpty {
            label = placeholder
        } else if !placeholder.isEmpty, placeholder != label, !help.contains(placeholder) {
            help = help.isEmpty ? placeholder : "\(help) \(placeholder)"
        }
        let identifier = attrs.string(kAXIdentifierAttribute) ?? ""
        // Fail closed when the 50 ms budget expires mid-read and yields an empty snapshot.
        if DispatchTime.now().uptimeNanoseconds >= deadline,
           role.isEmpty, title.isEmpty, label.isEmpty, help.isEmpty, identifier.isEmpty {
            return .timedOut
        }
        let subrole = attrs.string(kAXSubroleAttribute) ?? ""
        // Do not request user-entered text, even transiently, before
        // determining the role or for secure fields and editable controls.
        let value = reviewValue(role: role, subrole: subrole) {
            prepare(node, until: deadline) ? node.value : nil
        }
        if actionableChildTextRoles.contains(role),
           title.isEmpty, label.isEmpty, value.isEmpty, help.isEmpty, identifier.isEmpty {
            label = childActionLabel(for: node, deadline: deadline)
        }
        let enclosing = enclosingDialogContext(for: node, includeDefaultButton: includeDefaultButton, deadline: deadline)
        let provisional = AXTargetSnapshot(
            role: role,
            title: title,
            label: label,
            value: value,
            help: help,
            identifier: identifier,
            dialog: enclosing.dialog,
            defaultButton: enclosing.defaultButton
        )
        let resolvedDialog = enclosing.dialog.isEmpty
            ? highRiskWindowContext(for: provisional, windowTitle: enclosing.windowTitle)
            : enclosing.dialog
        var snapshot = AXTargetSnapshot(
            role: role,
            title: title,
            label: label,
            value: value,
            help: help,
            identifier: identifier,
            dialog: resolvedDialog,
            defaultButton: enclosing.defaultButton
        )
        // If the 50 ms budget expired before enclosing dialog context could be read,
        // fail closed on empty or generic ("OK" / "确定") controls so a hung destructive
        // dialog cannot silently slip through.
        if DispatchTime.now().uptimeNanoseconds >= deadline,
           resolvedDialog.isEmpty, enclosing.defaultButton.isEmpty,
           Self.isGenericOrEmpty(snapshot) {
            return .timedOut
        }
        snapshot.identity = .init(pid: pid, element: el)
        return .resolved(snapshot)
    }
}
