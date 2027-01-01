//! @contract: docs/design/client-contract.md (§4.1 Gate 4) & protocol/client-contract/ax_guard_cases.json,parity_matrix.json — keep Windows/macOS symmetric
//! Shared OS-neutral Gate 4 local high-risk semantic review rules (`LocalAXGuard`).
//!
//! Ported from macOS `app/Sources/FreefallClient/LocalAXGuard.swift` so Windows and
//! macOS share the same high-risk keywords (spending/payment, trading, deletion,
//! quit/shutdown), safe compound exclusions, generic/empty button detection, and
//! destructive key-chord rules. Native UIA/AX probes stay strictly local and are
//! never serialized or uploaded to any model.

use crate::lines::Line;

/// Default manual confirmation countdown (seconds) when a high-risk target matches.
pub const DEFAULT_COUNTDOWN_SECS: f64 = 3.0;
/// Strict local UIA/AX single-point query budget (50 ms) for ordinary clicks.
pub const QUERY_BUDGET_MS: u64 = 50;
/// Extended local UIA/AX query budget (200 ms) used for sensitive-intent prompts
/// and post-approval `confirm_token` re-verification so slow Windows Electron/Office/UWP
/// UIA providers do not falsely time out right after the user verbally approves.
pub const APPROVED_QUERY_BUDGET_MS: u64 = 200;

/// Lightweight local snapshot of the native accessibility control under a click point
/// or keyboard focus. Never serialized or transmitted over the wire.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct AxTargetSnapshot {
    pub role: String,
    pub title: String,
    pub label: String,
    pub value: String,
    pub help: String,
    pub identifier: String,
    pub dialog: String,
    /// Title/label of the enclosing dialog/window default button activated on Enter/Return.
    pub default_button: String,
}

impl AxTargetSnapshot {
    pub fn name_text(&self) -> String {
        join_non_empty(&[&self.title, &self.label])
    }

    pub fn metadata_text(&self) -> String {
        let split_id = split_camel_case_identifier(&self.identifier);
        join_non_empty(&[&self.help, &split_id])
    }

    pub fn visible_text(&self) -> String {
        join_non_empty(&[&self.title, &self.label, &self.value])
    }

    pub fn combined_text(&self) -> String {
        let split_id = split_camel_case_identifier(&self.identifier);
        join_non_empty(&[&self.title, &self.label, &self.value, &self.help, &split_id])
    }

    pub fn is_text_role(&self) -> bool {
        matches!(
            self.role.as_str(),
            "AXTextField"
                | "AXTextArea"
                | "AXSecureTextField"
                | "AXComboBox"
                | "AXSearchField"
                | "Edit"
                | "Document"
                | "ComboBox"
        )
    }

    pub fn is_multiline_text_role(&self) -> bool {
        matches!(self.role.as_str(), "AXTextArea" | "Document")
    }
}

/// Structured result of a single-point native UIA/AX probe within the 50 ms budget.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum AxReadOutcome {
    Resolved(AxTargetSnapshot),
    Empty,
    TimedOut,
    Unavailable(i32),
}

impl AxReadOutcome {
    pub fn snapshot(&self) -> Option<&AxTargetSnapshot> {
        match self {
            Self::Resolved(snap) => Some(snap),
            _ => None,
        }
    }

    pub fn is_failure(&self) -> bool {
        matches!(self, Self::TimedOut | Self::Unavailable(_))
    }
}

/// Result of evaluating an action against Gate 4 local semantic rules.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LocalRiskDecision {
    /// Safe to proceed immediately without confirmation.
    Allow,
    /// High-risk target, destructive chord, or fail-closed timeout on sensitive intent.
    RequireReview {
        /// Standard protocol error code if denied or headless (`local_ax_guard_cancelled` / `local_ax_guard_timeout`).
        refusal_error: &'static str,
        /// Short local human-readable summary for a confirmation card.
        summary: String,
        /// Matched keyword, chord label, or timeout tag (local diagnostics only).
        matched: String,
    },
}

const EXACT_NAMES: &[&str] = &["pay"];

pub const DEFAULT_RISK_KEYWORDS: &[&str] = &[
    // Spending / payment
    "付款",
    "支付",
    "扣款",
    "扣费",
    "扣費",
    "购买",
    "購買",
    "下单",
    "下單",
    "结账",
    "结算",
    "結帳",
    "結算",
    "充值",
    "充钱",
    "充錢",
    "续费",
    "續費",
    "转账",
    "轉帳",
    "汇款",
    "匯款",
    "打款",
    "发红包",
    "發紅包",
    "发送红包",
    "發送紅包",
    "开通会员",
    "付费",
    "付費",
    "消费",
    "消費",
    "提交订单",
    "提交訂單",
    "确认支付",
    "確認支付",
    "确认转账",
    "確認轉帳",
    "立即付款",
    "立即支付",
    "pay now",
    "checkout",
    "confirm payment",
    "purchase",
    "buy",
    "charge",
    "renew",
    "place order",
    "order now",
    "transfer money",
    "send money",
    "subscribe and pay",
    "payment",
    // Financial trading, funds transfer, lending, FX, and transaction signing
    "买入",
    "買入",
    "买进",
    "買進",
    "卖出",
    "賣出",
    "卖掉",
    "賣掉",
    "建仓",
    "建倉",
    "加仓",
    "加倉",
    "减仓",
    "減倉",
    "平仓",
    "平倉",
    "清仓",
    "清倉",
    "补仓",
    "補倉",
    "调仓",
    "調倉",
    "开仓",
    "開倉",
    "撤单",
    "撤單",
    "确认委托",
    "確認委託",
    "提交委托",
    "提交委託",
    "下单委托",
    "下單委託",
    "发起委托",
    "發起委託",
    "立即委托",
    "立即委託",
    "市价委托",
    "市價委託",
    "限价委托",
    "限價委託",
    "买入委托",
    "買入委託",
    "卖出委托",
    "賣出委託",
    "委托买入",
    "委託買入",
    "委托卖出",
    "委託賣出",
    "委托下单",
    "委託下單",
    "申购",
    "申購",
    "认购",
    "認購",
    "赎回",
    "贖回",
    "开通定投",
    "开启定投",
    "确认定投",
    "立即定投",
    "新增定投",
    "提现",
    "提現",
    "提取现金",
    "提取現金",
    "转出",
    "轉出",
    "转入",
    "轉入",
    "借款",
    "贷款",
    "貸款",
    "放款",
    "还款",
    "還款",
    "借钱",
    "借錢",
    "还钱",
    "還錢",
    "换汇",
    "換匯",
    "结汇",
    "結匯",
    "购汇",
    "購匯",
    "兑换",
    "兌換",
    "授权扣款",
    "授权支付",
    "授权转账",
    "授权交易",
    "授权代扣",
    "授權扣款",
    "授權支付",
    "授權轉帳",
    "授權交易",
    "开通免密",
    "开通自动续费",
    "开通自动扣款",
    "开通代扣",
    "開通免密",
    "開通自動續費",
    "開通自動扣款",
    "确认签名",
    "確認簽名",
    "授权签名",
    "授權簽名",
    "交易签名",
    "交易簽名",
    "合约签名",
    "合約簽名",
    "转账签名",
    "轉帳簽名",
    "钱包签名",
    "錢包簽名",
    "签名交易",
    "簽名交易",
    "签名确认",
    "簽名確認",
    "签名授权",
    "簽名授權",
    "sell",
    "withdraw",
    "withdrawal",
    "redeem",
    "cash out",
    "wire transfer",
    "bank transfer",
    "transfer funds",
    "send funds",
    "repay",
    "borrow",
    "liquidate",
    "close position",
    "short sell",
    "place buy order",
    "place sell order",
    "place limit order",
    "place market order",
    "submit order",
    "confirm order",
    "cancel order",
    "token swap",
    "swap token",
    "swap tokens",
    "confirm swap",
    "sign transaction",
    "sign tx",
    "sign order",
    "sign transfer",
    "sign contract",
    "confirm signature",
    "approve transaction",
    "approve tx",
    "approve spending",
    "approve allowance",
    "approve transfer",
    // Destructive / deletion / account & power exit
    // Note: bare everyday verbs ("清除", "重置", "重設", "移除", "remove") are
    // intentionally excluded so benign UI controls (e.g. Calculator "清除"/"全部清除",
    // form "重置", list item "移除"/"Remove") do not false-trigger; explicit destructive
    // compounds, demonstrative verb+object dialogs, and account/power exits remain guarded
    // (1:1 with macOS LocalAXGuard).
    "删除",
    "刪除",
    "永久删除",
    "永久刪除",
    "删掉",
    "刪掉",
    "清空",
    "抹掉",
    "永久清除",
    "格式化",
    "卸载",
    "卸載",
    "注销账号",
    "註銷帳號",
    "清除数据",
    "清除資料",
    "清除全部数据",
    "清除全部資料",
    "清除所有数据",
    "清除所有資料",
    "清除缓存和数据",
    "清除缓存与数据",
    "清除快取和資料",
    "清除快取與資料",
    "清除所有缓存和数据",
    "清除所有快取和資料",
    "清除缓存与网站数据",
    "清除快取與網站資料",
    "清除 cookie",
    "清除 cookies",
    "清除cookie",
    "清除cookies",
    "清除浏览数据",
    "清除瀏覽資料",
    "清除浏览记录",
    "清除瀏覽記錄",
    "清除浏览历史",
    "清除瀏覽歷史",
    "清除历史记录",
    "清除歷史記錄",
    "清除历史",
    "清除歷史",
    "清除聊天记录",
    "清除聊天記錄",
    "清除网站数据",
    "清除網站資料",
    "清除本地数据",
    "清除本地資料",
    "清除应用数据",
    "清除應用資料",
    "清除记忆",
    "清除記憶",
    "清除所有内容",
    "清除所有內容",
    "清除全部内容",
    "清除全部內容",
    "恢复出厂重置",
    "恢復出廠重置",
    "恢复出厂设置",
    "恢復出廠設置",
    "恢復原廠設定",
    "恢復原廠重設",
    "出厂重置",
    "出廠重置",
    "原廠重設",
    "重置此电脑",
    "重置电脑",
    "重設此電腦",
    "重設電腦",
    "重置设备",
    "重設設備",
    "重置系统",
    "重設系統",
    "重置网络",
    "重設網路",
    "重置浏览器设置",
    "重設瀏覽器設定",
    "重置所有内容和设置",
    "重置所有內容和設定",
    "重設所有內容和設定",
    "重置所有设置",
    "重置所有設置",
    "重置所有設定",
    "重設所有設定",
    "重置设置",
    "重置設置",
    "重置設定",
    "重設設定",
    "重置网络设置",
    "重置網路設定",
    "重設網路設定",
    "重置密码",
    "重置密碼",
    "重設密碼",
    "移除账号",
    "移除帳號",
    "移除账户",
    "移除帳戶",
    "移除成员",
    "移除成員",
    "移除群成员",
    "移除群成員",
    "移除团队成员",
    "移除團隊成員",
    "移除管理员",
    "移除管理員",
    "移除设备",
    "移除設備",
    "移除密钥",
    "移除密鑰",
    "移除银行卡",
    "移除銀行卡",
    "移除信用卡",
    "移除支付方式",
    "移除付款方式",
    "移除权限",
    "移除權限",
    "解散",
    "作废",
    "作廢",
    "注销",
    "註銷",
    "移到废纸篓",
    "移至废纸篓",
    "移到回收站",
    "移至回收站",
    "🗑",
    "退出登录",
    "退出登錄",
    "退出登入",
    "退出账号",
    "退出帳號",
    "退出账户",
    "退出帳戶",
    "登出",
    "关机",
    "關機",
    "重启",
    "重啟",
    "重新启动",
    "重新啟動",
    "delete",
    "permanently delete",
    "erase",
    "trash",
    "uninstall",
    "wipe",
    "empty trash",
    "discard changes",
    "format disk",
    "format drive",
    "format volume",
    "clear history",
    "clear browsing data",
    "clear all data",
    "clear chat history",
    "clear site data",
    "clear cookies",
    "clear cookies and site data",
    "clear cache and data",
    "factory reset",
    "reset this pc",
    "reset pc",
    "reset mac",
    "reset windows",
    "reset system",
    "reset to factory defaults",
    "reset to factory settings",
    "reset to default settings",
    "reset all content and settings",
    "reset browser settings",
    "reset chrome settings",
    "reset settings",
    "reset all settings",
    "reset network settings",
    "reset password",
    "remove account",
    "remove member",
    "remove user",
    "remove admin",
    "remove device",
    "remove key",
    "remove api key",
    "remove ssh key",
    "remove access token",
    "remove secret",
    "remove payment method",
    "remove card",
    "remove credit card",
    "remove debit card",
    "remove bank account",
    "remove from workspace",
    "remove from team",
    "remove access",
    "permanently remove",
    "shut down",
    "shutdown",
    "reboot",
    "restart now",
    "restart computer",
    "restart pc",
    "restart mac",
    "restart system",
    "sign out",
    "signout",
    "log out",
    "logout",
    // Outbound send actions (buttons/menu items; editable inputs only prompt on Return submit)
    "发送",
    "發送",
    "立即发送",
    "立即發送",
    "确认发送",
    "確認發送",
    "发送消息",
    "發送消息",
    "发送邮件",
    "發送郵件",
    "发出",
    "發出",
    "传送",
    "傳送",
    "传送消息",
    "傳送訊息",
    "send",
    "resend",
    "send now",
    "send message",
    "send email",
    "send mail",
    "send reply",
    "post reply",
    // Exact-name tokens
    "pay",
];

const SEND_RISK_KEYWORDS: &[&str] = &[
    "发送",
    "發送",
    "立即发送",
    "立即發送",
    "确认发送",
    "確認發送",
    "发送消息",
    "發送消息",
    "发送邮件",
    "發送郵件",
    "发出",
    "發出",
    "传送",
    "傳送",
    "传送消息",
    "傳送訊息",
    "send",
    "resend",
    "send now",
    "send message",
    "send email",
    "send mail",
    "send reply",
    "post reply",
];

const SEARCH_OR_ADDRESS_HINTS: &[&str] = &[
    "搜索",
    "查找",
    "筛选",
    "过滤",
    "地址",
    "百度搜索",
    "百度一下",
    "search",
    "find",
    "filter",
    "address",
    "url",
    "location",
];

const CHAT_OR_MAIL_COMPOSER_HINTS: &[&str] = &[
    "消息", "聊天", "回复", "回覆", "评论", "評論", "私信", "发给", "發給", "发送", "發送", "传送", "傳送", "邮件",
    "郵件", "写信", "寫信", "群聊", "chat", "message", "reply", "comment", "composer", "send", "mail", "imessage",
    "dm",
];

const DOCUMENT_FILE_EXTENSIONS: &[&str] = &[
    ".md", ".txt", ".doc", ".docx", ".rtf", ".pages", ".tex", ".csv", ".py", ".swift", ".rs", ".js", ".ts", ".tsx",
    ".jsx", ".json", ".yaml", ".yml", ".html", ".css",
];

const SAFE_EXACT_SEND_LABELS: &[&str] = &[
    "已发送",
    "已發送",
    "已发出",
    "已發出",
    "已传送",
    "已傳送",
    "发件箱",
    "發件箱",
    "发送箱",
    "發送箱",
    "发送人",
    "發送人",
    "发送者",
    "發送者",
    "发送方",
    "發送方",
    "send history",
    "send settings",
    "send status",
    "send log",
    "send logs",
    "auto send settings",
];

const SAFE_SEND_NAVIGATION_SUFFIXES: &[&str] = &[
    "记录",
    "記錄",
    "历史",
    "歷史",
    "设置",
    "設置",
    "状态",
    "狀態",
    "时间",
    "時間",
    "方式",
    "失败",
    "失敗",
    "成功",
    "明细",
    "明細",
    "列表",
    "偏好",
    "history",
    "settings",
    "preferences",
    "status",
];

pub const DEFAULT_SAFE_PHRASES: &[&str] = &[
    "保存草稿",
    "存草稿",
    "save draft",
    "取消",
    "cancel",
    "关闭",
    "close",
    "不了",
    "暂不",
    "返回",
    "back",
    "no",
    "dismiss",
    "退出全屏",
    "退出全屏幕",
    "退出全螢幕",
    "exit full screen",
    "稍后重启",
    "稍後重啟",
    "暂不重启",
    "暫不重啟",
    "不重启",
    "不重啟",
    "取消重启",
    "取消重啟",
    "稍后重新启动",
    "稍後重新啟動",
    "暂不重新启动",
    "暫不重新啟動",
    "不重新启动",
    "不重新啟動",
    "取消重新启动",
    "取消重新啟動",
    "稍后关机",
    "稍後關機",
    "暂不关机",
    "暫不關機",
    "不关机",
    "不關機",
    "取消关机",
    "取消關機",
    "restart later",
    "reboot later",
    "cancel restart",
    "cancel shutdown",
    "don't restart",
    "do not restart",
    "don't shut down",
    "do not shut down",
    "not now",
];

const GENERIC_NAMES: &[&str] = &[
    "确定", "確定", "确认", "確認", "继续", "繼續", "是", "好", "提交", "ok", "yes", "confirm", "continue", "submit",
    "proceed",
];

fn safe_compound_exclusions(keyword: &str) -> &'static [&'static str] {
    match keyword {
        "支付" => &["支付设置", "支付方式", "支付记录", "支付宝", "支付寶"],
        "清空" => &["清空搜索", "清空搜尋", "清空筛选", "清空篩選", "清空过滤", "清空過濾"],
        "重启" => &[
            "稍后重启",
            "暂不重启",
            "不重启",
            "取消重启",
            "重启应用",
            "重启窗口",
            "重启计时",
            "重启程序",
            "重启服务",
            "自动重启",
            "定时重启",
            "重启设置",
            "重启记录",
            "重启日志",
            "重启计划",
            "重启选项",
        ],
        "重啟" => &[
            "稍後重啟",
            "暫不重啟",
            "不重啟",
            "取消重啟",
            "重啟應用",
            "重啟視窗",
            "重啟計時",
            "重啟程式",
            "重啟服務",
            "自動重啟",
            "定時重啟",
            "重啟設定",
            "重啟設置",
            "重啟記錄",
            "重啟紀錄",
            "重啟日誌",
            "重啟計畫",
            "重啟選項",
        ],
        "重新启动" => &[
            "稍后重新启动",
            "暂不重新启动",
            "不重新启动",
            "取消重新启动",
            "重新启动应用",
            "自动重新启动",
            "定时重新启动",
            "重新启动设置",
            "重新启动记录",
        ],
        "重新啟動" => &[
            "稍後重新啟動",
            "暫不重新啟動",
            "不重新啟動",
            "取消重新啟動",
            "重新啟動應用",
            "自動重新啟動",
            "定時重新啟動",
            "重新啟動設定",
            "重新啟動設置",
            "重新啟動記錄",
            "重新啟動紀錄",
        ],
        "关机" => &[
            "稍后关机",
            "暂不关机",
            "取消关机",
            "定时关机",
            "自动关机",
            "关机计划",
            "关机设置",
            "关机记录",
            "关机日志",
            "关机倒计时",
        ],
        "關機" => &[
            "稍後關機",
            "暫不關機",
            "取消關機",
            "定時關機",
            "自動關機",
            "關機計畫",
            "關機設定",
            "關機設置",
            "關機記錄",
            "關機紀錄",
            "關機日誌",
            "關機倒數",
        ],
        "退出登录" => &["自动退出登录", "退出登录设置", "退出登录记录", "退出登录日志"],
        "退出登錄" => &[
            "自動退出登錄",
            "退出登錄設定",
            "退出登錄設置",
            "退出登錄記錄",
            "退出登錄紀錄",
            "退出登錄日誌",
        ],
        "退出登入" => &[
            "自動退出登入",
            "退出登入設定",
            "退出登入設置",
            "退出登入記錄",
            "退出登入紀錄",
            "退出登入日誌",
        ],
        "登出" => &[
            "自动登出",
            "自動登出",
            "登出设置",
            "登出設定",
            "登出設置",
            "登出记录",
            "登出記錄",
            "登出紀錄",
            "登出日志",
            "登出日誌",
        ],
        "重置密码" => &["重置密码说明", "重置密码帮助", "重置密码指南", "重置密码教程"],
        "重置密碼" => &["重置密碼說明", "重置密碼幫助", "重置密碼指南", "重置密碼教學"],
        "重設密碼" => &["重設密碼說明", "重設密碼幫助", "重設密碼指南", "重設密碼教學"],
        "重置设置" => &["重置设置说明", "重置设置帮助"],
        "重置設置" => &["重置設置說明", "重置設置幫助"],
        "重置設定" => &["重置設定說明", "重置設定幫助"],
        "重設設定" => &["重設設定說明", "重設設定幫助"],
        "reboot" => &[
            "reboot later",
            "auto reboot",
            "reboot settings",
            "reboot schedule",
            "reboot log",
            "reboot history",
        ],
        "shutdown" => &[
            "shutdown timer",
            "shutdown settings",
            "shutdown schedule",
            "shutdown log",
            "shutdown history",
            "auto shutdown",
        ],
        "shut down" => &[
            "shut down timer",
            "shut down settings",
            "shut down schedule",
            "auto shut down",
        ],
        "sign out" => &["sign out settings", "sign out history", "auto sign out"],
        "signout" => &["signout settings", "signout history", "auto signout"],
        "log out" => &["log out settings", "log out history", "auto log out"],
        "logout" => &["logout settings", "logout history", "auto logout"],
        "reset password" => &["reset password help", "reset password guide", "reset password docs"],
        "reset settings" => &["reset settings help", "reset settings guide"],
        "发送" => &["已发送", "发送箱", "发件箱", "定时发送设置", "自动发送设置"],
        "發送" => &["已發送", "發送箱", "發件箱", "定時發送設置", "自動發送設置"],
        "发出" => &["已发出"],
        "發出" => &["已發出"],
        "传送" => &["已传送"],
        "傳送" => &["已傳送"],
        "payment" => &[
            "payment details",
            "payment method",
            "payment methods",
            "payment settings",
            "payment history",
            "payment info",
        ],
        "买入" => &[
            "买入价",
            "买入价格",
            "买入评级",
            "买入建议",
            "买入信号",
            "买入记录",
            "买入明细",
            "买入榜",
            "买入量",
        ],
        "買入" => &[
            "買入價",
            "買入價格",
            "買入評級",
            "買入建議",
            "買入信號",
            "買入記錄",
            "買入明細",
            "買入榜",
            "買入量",
        ],
        "卖出" => &[
            "卖出价",
            "卖出价格",
            "卖出评级",
            "卖出建议",
            "卖出信号",
            "卖出记录",
            "卖出明细",
            "卖出榜",
            "卖出量",
        ],
        "賣出" => &[
            "賣出價",
            "賣出價格",
            "賣出評級",
            "賣出建議",
            "賣出信號",
            "賣出記錄",
            "賣出明細",
            "賣出榜",
            "賣出量",
        ],
        "建仓" => &["建仓记录", "建仓明细"],
        "建倉" => &["建倉記錄", "建倉明細"],
        "加仓" => &["加仓记录", "加仓明细"],
        "加倉" => &["加倉記錄", "加倉明細"],
        "减仓" => &["减仓记录", "减仓明细"],
        "減倉" => &["減倉記錄", "減倉明細"],
        "平仓" => &["平仓记录", "平仓明细"],
        "平倉" => &["平倉記錄", "平倉明細"],
        "清仓" => &["清仓记录", "清仓明细"],
        "清倉" => &["清倉記錄", "清倉明細"],
        "补仓" => &["补仓记录", "补仓明细"],
        "補倉" => &["補倉記錄", "補倉明細"],
        "调仓" => &["调仓记录", "调仓明细"],
        "調倉" => &["調倉記錄", "調倉明細"],
        "开仓" => &["开仓记录", "开仓明细"],
        "開倉" => &["開倉記錄", "開倉明細"],
        "撤单" => &["撤单记录", "撤单明细"],
        "撤單" => &["撤單記錄", "撤單明細"],
        "申购" => &["申购记录", "申购费率", "申购状态", "申购规则", "申购明细"],
        "申購" => &["申購記錄", "申購費率", "申購狀態", "申購規則", "申購明細"],
        "认购" => &["认购记录", "认购费率", "认购规则", "认购明细"],
        "認購" => &["認購記錄", "認購費率", "認購規則", "認購明細"],
        "赎回" => &["赎回记录", "赎回费率", "赎回状态", "赎回规则", "赎回明细"],
        "贖回" => &["贖回記錄", "贖回費率", "贖回狀態", "贖回規則", "贖回明細"],
        "提现" => &["提现记录", "提现方式", "提现规则", "提现额度", "提现明细", "提现说明"],
        "提現" => &["提現記錄", "提現方式", "提現規則", "提現額度", "提現明細", "提現說明"],
        "转出" => &["转出记录", "转出明细", "转出规则"],
        "轉出" => &["轉出記錄", "轉出明細", "轉出規則"],
        "转入" => &[
            "转入记录",
            "转入明细",
            "转入规则",
            "转入后台",
            "转入草稿",
            "转入人工",
            "转入客服",
            "转入编辑",
            "转入下一步",
            "转入详情",
            "转入会议",
        ],
        "轉入" => &[
            "轉入記錄",
            "轉入明細",
            "轉入規則",
            "轉入後台",
            "轉入草稿",
            "轉入人工",
            "轉入客服",
            "轉入編輯",
            "轉入下一步",
            "轉入詳情",
            "轉入會議",
        ],
        "借款" => &["借款记录", "借款明细", "借款利率", "借款规则"],
        "贷款" => &["贷款记录", "贷款明细", "贷款利率", "贷款计算", "贷款规则"],
        "貸款" => &["貸款記錄", "貸款明細", "貸款利率", "貸款計算", "貸款規則"],
        "还款" => &["还款记录", "还款计划", "还款日历", "还款明细"],
        "還款" => &["還款記錄", "還款計劃", "還款日曆", "還款明細"],
        "换汇" => &["换汇记录", "换汇额度"],
        "換匯" => &["換匯記錄", "換匯額度"],
        "结汇" => &["结汇记录", "结汇额度"],
        "結匯" => &["結匯記錄", "結匯額度"],
        "购汇" => &["购汇记录", "购汇额度"],
        "購匯" => &["購匯記錄", "購匯額度"],
        "兑换" => &[
            "兑换码",
            "兑换记录",
            "兑换率",
            "兑换比例",
            "兑换规则",
            "兑换说明",
            "兑换中心",
            "兑换商城",
            "兑换专区",
        ],
        "兌換" => &[
            "兌換碼",
            "兌換記錄",
            "兌換率",
            "兌換比例",
            "兌換規則",
            "兌換說明",
            "兌換中心",
            "兌換商城",
            "兌換專區",
        ],
        "sell" => &[
            "sell price",
            "sell rating",
            "sell signal",
            "sell volume",
            "sell history",
            "sell side",
            "sell through",
            "sell sheet",
        ],
        "withdraw" => &[
            "withdraw history",
            "withdraw record",
            "withdraw limit",
            "withdraw fee",
            "withdraw status",
            "withdraw rule",
        ],
        "withdrawal" => &[
            "withdrawal history",
            "withdrawal record",
            "withdrawal limit",
            "withdrawal fee",
            "withdrawal status",
            "withdrawal rule",
        ],
        "redeem" => &["redeem code", "redeem history", "redeem record", "redeem rules"],
        _ => &[],
    }
}

fn join_non_empty(parts: &[&str]) -> String {
    let mut out = String::new();
    for p in parts {
        let t = p.trim();
        if t.is_empty() {
            continue;
        }
        if !out.is_empty() {
            out.push(' ');
        }
        out.push_str(t);
    }
    out
}

pub fn is_backs_out(snap: &AxTargetSnapshot) -> bool {
    let is_safe = |s: &str| DEFAULT_SAFE_PHRASES.iter().any(|p| s == p.to_lowercase());
    let title = snap.title.trim().to_lowercase();
    let label = snap.label.trim().to_lowercase();
    let parts: Vec<&str> = [title.as_str(), label.as_str()]
        .into_iter()
        .filter(|s| !s.is_empty())
        .collect();
    if !parts.is_empty() {
        if parts.iter().all(|s| is_safe(s)) {
            return true;
        }
        let joined = snap.name_text().trim().to_lowercase();
        return is_safe(&joined);
    }
    let fallback = snap.combined_text().trim().to_lowercase();
    if fallback.is_empty() {
        return false;
    }
    is_safe(&fallback)
}

pub fn is_generic_or_empty(snap: Option<&AxTargetSnapshot>, for_return_submit: bool) -> bool {
    let Some(snap) = snap else {
        return true;
    };
    if for_return_submit
        && !snap.default_button.is_empty()
        && (!snap.is_multiline_text_role() || !snap.dialog.is_empty())
    {
        let btn = AxTargetSnapshot {
            role: "Button".into(),
            title: snap.default_button.clone(),
            ..Default::default()
        };
        return is_generic_or_empty(Some(&btn), false);
    }
    if is_backs_out(snap) {
        return false;
    }
    let val = if snap.is_text_role() { "" } else { snap.value.as_str() };
    [snap.title.as_str(), snap.label.as_str(), val, snap.help.as_str()]
        .iter()
        .all(|f| {
            let n = f.trim().to_lowercase();
            n.is_empty() || GENERIC_NAMES.iter().any(|g| n == *g)
        })
}

fn ascii_word_contains(haystack: &str, needle: &str) -> bool {
    if needle.is_empty() || haystack.len() < needle.len() {
        return false;
    }
    let hb = haystack.as_bytes();
    let nb = needle.as_bytes();
    let is_word = |b: u8| b.is_ascii_alphanumeric() || b == b'_';
    let mut pos = 0;
    while let Some(idx) = haystack[pos..].find(needle) {
        let start = pos + idx;
        let end = start + nb.len();
        let left_ok = start == 0 || !is_word(hb[start - 1]);
        let right_ok = end == hb.len() || !is_word(hb[end]);
        if left_ok && right_ok {
            return true;
        }
        pos = start + 1;
    }
    false
}

fn strip_safe_compounds(text: &str, keyword: &str) -> String {
    let exclusions = safe_compound_exclusions(keyword);
    if exclusions.is_empty() {
        return text.to_string();
    }
    // 清空 exceptions clear a search box or filter; a label naming saved
    // history (清空搜尋記錄 / 清空搜尋歷史) still deletes stored data.
    if keyword == "清空" && ["记录", "記錄", "紀錄", "纪录", "历史", "歷史"].iter().any(|m| text.contains(*m)) {
        return text.to_string();
    }
    let mut out = text.to_string();
    for phrase in exclusions {
        out = out.replace(phrase, "");
    }
    out
}

fn is_send_keyword(kw: &str) -> bool {
    let lower = kw.to_lowercase();
    SEND_RISK_KEYWORDS.iter().any(|s| s.to_lowercase() == lower)
}

pub fn is_search_or_address_field(snap: &AxTargetSnapshot) -> bool {
    if snap.role == "AXSearchField" {
        return true;
    }
    if !snap.is_text_role() {
        return false;
    }
    let lower = join_non_empty(&[&snap.title, &snap.label, &snap.help])
        .trim()
        .to_lowercase();
    if lower.is_empty() {
        return false;
    }
    SEARCH_OR_ADDRESS_HINTS.iter().any(|hint| {
        if hint.is_ascii() {
            ascii_word_contains(&lower, hint)
        } else {
            lower.contains(hint)
        }
    })
}

fn is_safe_send_navigation_label(raw: &str) -> bool {
    let lower = raw.trim().to_lowercase().replace(['-', '_'], " ");
    if lower.is_empty() {
        return false;
    }
    if SAFE_EXACT_SEND_LABELS.iter().any(|exact| *exact == lower) {
        return true;
    }
    SAFE_SEND_NAVIGATION_SUFFIXES.iter().any(|suffix| {
        if suffix.is_ascii() {
            lower == *suffix || lower.ends_with(&format!(" {suffix}"))
        } else {
            lower.ends_with(suffix)
        }
    })
}

pub fn is_chat_or_mail_composer(snap: &AxTargetSnapshot) -> bool {
    if !snap.is_text_role() || is_search_or_address_field(snap) {
        return false;
    }
    let lower_name = snap.name_text().trim().to_lowercase();
    if !lower_name.is_empty() && DOCUMENT_FILE_EXTENSIONS.iter().any(|ext| lower_name.ends_with(ext)) {
        return false;
    }
    let lower = join_non_empty(&[&snap.title, &snap.label, &snap.help])
        .trim()
        .to_lowercase();
    if lower.is_empty() {
        return false;
    }
    CHAT_OR_MAIL_COMPOSER_HINTS.iter().any(|hint| {
        if hint.is_ascii() {
            ascii_word_contains(&lower, hint)
        } else {
            lower.contains(hint)
        }
    })
}

/// Split ASCII camelCase/PascalCase boundaries ONLY on programmatic identifiers
/// (`AutomationId` / `AXIdentifier`) so `factoryReset` / `removeAPIKey` match
/// multi-word ASCII keywords without false-splitting visible brand labels like `SendGrid`
/// (1:1 with macOS `LocalAXGuard.splitCamelCaseIdentifier`).
fn split_camel_case_identifier(identifier: &str) -> String {
    if identifier.is_empty() {
        return String::new();
    }
    let chars: Vec<char> = identifier.chars().collect();
    let mut out = String::with_capacity(identifier.len() + 4);
    for i in 0..chars.len() {
        let cur = chars[i];
        if cur.is_ascii_uppercase() && i > 0 {
            let prev = chars[i - 1];
            let prev_lower_or_digit = prev.is_ascii_lowercase() || prev.is_ascii_digit();
            let next_lower = i + 1 < chars.len() && chars[i + 1].is_ascii_lowercase();
            if prev_lower_or_digit || (prev.is_ascii_uppercase() && next_lower) {
                out.push(' ');
            }
        }
        out.push(cur);
    }
    out
}

const STRUCTURED_PASSIVE_STRIPS: &[&str] = &[
    "重置密码说明",
    "重置密码帮助",
    "重置密码指南",
    "重置密码教程",
    "重置密碼說明",
    "重置密碼幫助",
    "重置密碼指南",
    "重置密碼教學",
    "重設密碼說明",
    "重設密碼幫助",
    "重設密碼指南",
    "重設密碼教學",
    "重置设置说明",
    "重置设置帮助",
    "重置設置說明",
    "重置設置幫助",
    "重置設定說明",
    "重置設定幫助",
    "重設設定說明",
    "重設設定幫助",
    "reset password help",
    "reset password guide",
    "reset password docs",
    "reset settings help",
    "reset settings guide",
];

/// Whitelisted Chinese demonstrative/scope fillers allowed directly between a
/// destructive verb (`清除`/`重置`/`重設`/`移除`) and its destructive object noun.
/// Ordered longest-first for deterministic greedy consumption (1:1 with macOS).
const ZH_STRUCTURED_ALLOWED_FILLERS: &[&str] = &[
    "全部",
    "所有",
    "当前",
    "當前",
    "所选",
    "所選",
    "已选",
    "已選",
    "我的",
    "你的",
    "您的",
    "本地",
    "网站",
    "網站",
    "网页",
    "網頁",
    "应用",
    "應用",
    "系统",
    "系統",
    "网络",
    "網路",
    "浏览",
    "瀏覽",
    "浏览器",
    "瀏覽器",
    "缓存",
    "快取",
    "cookies",
    "cookie",
    "聊天",
    "账号",
    "帳號",
    "账户",
    "帳戶",
    "设备",
    "設備",
    "团队",
    "團隊",
    "默认",
    "默認",
    "预设",
    "預設",
    "上的",
    "里的",
    "中的",
    "此",
    "该",
    "該",
    "这",
    "這",
    "本",
    "的",
    "个",
    "個",
    "台",
    "条",
    "條",
    "项",
    "項",
    "位",
    "名",
    "张",
    "張",
    "群",
    "为",
    "為",
    "成",
    "回",
    "至",
    "到",
    "和",
    "与",
    "與",
    "及",
    "、",
    " ",
];

const ZH_STRUCTURED_RULES: &[(&str, &[(&str, &str)])] = &[
    (
        "清除",
        &[
            ("所有内容", "清除所有内容"),
            ("所有內容", "清除所有內容"),
            ("全部内容", "清除全部内容"),
            ("全部內容", "清除全部內容"),
            ("浏览数据", "清除浏览数据"),
            ("瀏覽資料", "清除瀏覽資料"),
            ("浏览记录", "清除浏览记录"),
            ("瀏覽記錄", "清除瀏覽記錄"),
            ("浏览历史", "清除浏览历史"),
            ("瀏覽歷史", "清除瀏覽歷史"),
            ("网站数据", "清除网站数据"),
            ("網站資料", "清除網站資料"),
            ("聊天记录", "清除聊天记录"),
            ("聊天記錄", "清除聊天記錄"),
            ("全部记录", "清除全部记录"),
            ("所有记录", "清除所有记录"),
            ("全部記錄", "清除全部記錄"),
            ("所有記錄", "清除所有記錄"),
            ("cookies", "清除网站数据"),
            ("cookie", "清除网站数据"),
            ("数据", "清除数据"),
            ("資料", "清除資料"),
            ("历史", "清除历史"),
            ("歷史", "清除歷史"),
            ("记忆", "清除记忆"),
            ("記憶", "清除記憶"),
        ],
    ),
    (
        "重置",
        &[
            ("所有内容", "重置所有内容"),
            ("所有內容", "重置所有內容"),
            ("全部内容", "重置全部内容"),
            ("全部內容", "重置全部內容"),
            ("电脑", "重置电脑"),
            ("電腦", "重置電腦"),
            ("设备", "重置设备"),
            ("設備", "重置設備"),
            ("系统", "重置系统"),
            ("系統", "重置系統"),
            ("网络", "重置网络设置"),
            ("網路", "重置網路設定"),
            ("出厂", "出厂重置"),
            ("原廠", "原廠重設"),
            ("设置", "重置设置"),
            ("設置", "重置設置"),
            ("設定", "重置設定"),
            ("密码", "重置密码"),
            ("密碼", "重置密碼"),
        ],
    ),
    (
        "重設",
        &[
            ("所有内容", "重設所有内容"),
            ("所有內容", "重設所有內容"),
            ("全部内容", "重設全部内容"),
            ("全部內容", "重設全部內容"),
            ("电脑", "重設电脑"),
            ("電腦", "重設電腦"),
            ("设备", "重設设备"),
            ("設備", "重設設備"),
            ("系统", "重設系统"),
            ("系統", "重設系統"),
            ("网络", "重設网络设置"),
            ("網路", "重設網路設定"),
            ("出厂", "出厂重置"),
            ("原廠", "原廠重設"),
            ("设置", "重設设置"),
            ("設置", "重設設置"),
            ("設定", "重設設定"),
            ("密码", "重設密碼"),
            ("密碼", "重設密碼"),
        ],
    ),
    (
        "移除",
        &[
            ("账号", "移除账号"),
            ("帳號", "移除帳號"),
            ("账户", "移除账户"),
            ("帳戶", "移除帳戶"),
            ("成员", "移除成员"),
            ("成員", "移除成員"),
            ("管理员", "移除管理员"),
            ("管理員", "移除管理員"),
            ("设备", "移除设备"),
            ("設備", "移除設備"),
            ("密钥", "移除密钥"),
            ("密鑰", "移除密鑰"),
            ("令牌", "移除密钥"),
            ("凭证", "移除密钥"),
            ("憑證", "移除密鑰"),
            ("银行卡", "移除银行卡"),
            ("銀行卡", "移除銀行卡"),
            ("信用卡", "移除信用卡"),
            ("支付方式", "移除支付方式"),
            ("付款方式", "移除付款方式"),
            ("权限", "移除权限"),
            ("權限", "移除權限"),
        ],
    ),
];

const EN_STRUCTURED_FILLERS: &[&str] = &[
    "this", "that", "these", "those", "the", "your", "my", "our", "all", "selected", "current", "existing", "saved",
    "stored", "browsing", "web", "site", "local", "app", "chat", "api", "ssh", "access", "auth", "credit", "debit",
    "bank", "payment", "network", "browser", "chrome", "safari", "edge", "firefox", "system", "cache", "cached",
    "cookie", "cookies", "default", "defaults", "to", "from", "of", "and", "content", "contents", "method", "methods",
];

fn en_structured_object_label(verb: &str, tok: &str) -> Option<&'static str> {
    match (verb, tok) {
        ("remove", "account" | "accounts") => Some("remove account"),
        ("remove", "member" | "members") => Some("remove member"),
        ("remove", "user" | "users") => Some("remove user"),
        ("remove", "admin" | "admins") => Some("remove admin"),
        ("remove", "device" | "devices") => Some("remove device"),
        ("remove", "key" | "keys" | "token" | "tokens" | "secret" | "secrets") => Some("remove key"),
        ("remove", "card" | "cards") => Some("remove card"),
        ("remove", "method" | "methods") => Some("remove payment method"),
        ("remove", "workspace") => Some("remove from workspace"),
        ("remove", "team") => Some("remove from team"),
        ("remove", "access" | "permission" | "permissions") => Some("remove access"),
        ("reset", "pc" | "computer" | "device") => Some("reset pc"),
        ("reset", "mac") => Some("reset mac"),
        ("reset", "windows") => Some("reset windows"),
        ("reset", "system") => Some("reset system"),
        ("reset", "password") => Some("reset password"),
        ("reset", "settings") => Some("reset settings"),
        ("reset", "network") => Some("reset network settings"),
        ("reset", "factory" | "defaults") => Some("factory reset"),
        ("clear", "history") => Some("clear history"),
        ("clear", "data" | "memory" | "memories") => Some("clear all data"),
        ("clear", "cookie" | "cookies") => Some("clear cookies"),
        ("clear", "content" | "contents") => Some("clear all content"),
        ("restart", "now") => Some("restart now"),
        ("restart", "computer") => Some("restart computer"),
        ("restart", "pc") => Some("restart pc"),
        ("restart", "mac") => Some("restart mac"),
        ("restart", "system") => Some("restart system"),
        _ => None,
    }
}

const ZH_DIALOG_DESTRUCTIVE_VERBS: &[&str] = &["清除", "重置", "重設", "移除"];

const ZH_DIALOG_DESTRUCTIVE_OBJECTS: &[&str] = &[
    "出厂",
    "原廠",
    "电脑",
    "電腦",
    "设备",
    "設備",
    "系统",
    "系統",
    "账号",
    "帳號",
    "账户",
    "帳戶",
    "管理员",
    "管理員",
    "成员",
    "成員",
    "密钥",
    "密鑰",
    "银行卡",
    "銀行卡",
    "信用卡",
    "支付方式",
    "付款方式",
    "浏览数据",
    "瀏覽資料",
    "历史记录",
    "歷史記錄",
    "网站数据",
    "網站資料",
    "聊天记录",
    "聊天記錄",
    "所有数据",
    "所有資料",
    "全部数据",
    "全部資料",
    "密码",
    "密碼",
    "cookie",
];

const EN_DIALOG_DESTRUCTIVE_VERBS: &[&str] = &["clear", "reset", "remove"];

const EN_DIALOG_DESTRUCTIVE_OBJECTS: &[&str] = &[
    "factory",
    "device",
    "computer",
    "account",
    "member",
    "admin",
    "ssh key",
    "api key",
    "access token",
    "credit card",
    "debit card",
    "bank account",
    "payment method",
    "browsing data",
    "site data",
    "cookies",
    "all data",
    "chat history",
    "password",
    "workspace",
    "team",
];

fn match_structured_destructive_phrase(lower: &str, is_dialog_context: bool) -> Option<&'static str> {
    let mut cleaned = lower.to_string();
    for phrase in STRUCTURED_PASSIVE_STRIPS {
        if !phrase.is_ascii() {
            cleaned = cleaned.replace(phrase, "");
        }
    }
    let mut ascii_cleaned = cleaned.replace(['-', '_'], " ");
    for phrase in STRUCTURED_PASSIVE_STRIPS {
        if phrase.is_ascii() {
            ascii_cleaned = ascii_cleaned.replace(phrase, "");
        }
    }
    if cleaned.trim().is_empty() {
        return None;
    }
    for &(verb, objects) in ZH_STRUCTURED_RULES {
        let mut offset = 0usize;
        while let Some(pos) = cleaned[offset..].find(verb) {
            let after = offset + pos + verb.len();
            let mut rest = &cleaned[after..];
            for step in 0..=6 {
                for &(obj, label) in objects {
                    if rest.starts_with(obj) {
                        return Some(label);
                    }
                }
                if step == 6 {
                    break;
                }
                let Some(&filler) = ZH_STRUCTURED_ALLOWED_FILLERS.iter().find(|&&f| rest.starts_with(f)) else {
                    break;
                };
                rest = &rest[filler.len()..];
            }
            offset = after;
        }
    }
    let tokens: Vec<&str> = ascii_cleaned
        .split(|c: char| !(c.is_ascii_alphanumeric()))
        .filter(|t| !t.is_empty())
        .collect();
    for i in 0..tokens.len() {
        let verb = tokens[i];
        if !matches!(verb, "remove" | "reset" | "clear" | "restart") {
            continue;
        }
        let mut j = i + 1;
        let mut steps = 0usize;
        while j < tokens.len() && steps < 5 {
            let tok = tokens[j];
            if let Some(label) = en_structured_object_label(verb, tok) {
                let between = &tokens[(i + 1)..j];
                let gated_out = (matches!(tok, "method" | "methods") && !between.contains(&"payment"))
                    || (verb == "clear" && matches!(tok, "content" | "contents") && !between.contains(&"all"))
                    || (verb == "remove" && matches!(tok, "workspace" | "team") && !between.contains(&"from"))
                    || (verb == "reset" && tok == "defaults" && !between.contains(&"factory"));
                if !gated_out {
                    return Some(label);
                }
            }
            if !EN_STRUCTURED_FILLERS.contains(&tok) {
                break;
            }
            j += 1;
            steps += 1;
        }
    }
    if is_dialog_context {
        if ZH_DIALOG_DESTRUCTIVE_VERBS.iter().any(|v| cleaned.contains(v))
            && let Some(&obj) = ZH_DIALOG_DESTRUCTIVE_OBJECTS.iter().find(|&&o| cleaned.contains(o))
        {
            return Some(obj);
        }
        if EN_DIALOG_DESTRUCTIVE_VERBS
            .iter()
            .any(|v| ascii_word_contains(&ascii_cleaned, v))
            && let Some(&obj) = EN_DIALOG_DESTRUCTIVE_OBJECTS
                .iter()
                .find(|&&o| ascii_word_contains(&ascii_cleaned, o))
        {
            return Some(obj);
        }
    }
    None
}

fn match_keyword_in_text(
    raw_text: &str,
    title: &str,
    label: &str,
    help: &str,
    include_send: bool,
    is_dialog_context: bool,
) -> Option<&'static str> {
    let lower = raw_text.trim().to_lowercase();
    if lower.is_empty() {
        return None;
    }
    let ascii_norm = lower.replace(['-', '_'], " ");
    for &kw in DEFAULT_RISK_KEYWORDS {
        if !include_send && is_send_keyword(kw) {
            continue;
        }
        let k = kw.to_lowercase();
        let is_ascii = k.is_ascii();
        let base = if is_ascii { ascii_norm.as_str() } else { lower.as_str() };
        let sanitized = strip_safe_compounds(base, &k);
        if sanitized.trim().is_empty() {
            continue;
        }
        if EXACT_NAMES.contains(&k.as_str()) {
            let exact = [title, label, help]
                .iter()
                .any(|name| name.split('&').any(|seg| seg.trim().to_lowercase() == k));
            if exact {
                return Some(kw);
            }
        } else if is_ascii {
            if ascii_word_contains(&sanitized, &k) {
                return Some(kw);
            }
        } else if sanitized.contains(&k) {
            return Some(kw);
        }
    }
    match_structured_destructive_phrase(&lower, is_dialog_context)
}

/// Promotes a top-level window title into dialog context only for generic or
/// untitled non-text controls when the window title itself signals payment or
/// destructive risk (1:1 with macOS `LocalAXGuard.highRiskWindowContext`).
pub fn high_risk_window_context(snap: &AxTargetSnapshot, window_title: &str) -> String {
    let trimmed = window_title.trim();
    if trimmed.is_empty() || !snap.dialog.is_empty() {
        return snap.dialog.clone();
    }
    if snap.is_text_role() || !is_generic_or_empty(Some(snap), false) {
        return String::new();
    }
    if match_keyword_in_text(trimmed, trimmed, "", "", false, false).is_none() {
        return String::new();
    }
    trimmed.chars().take(120).collect()
}

/// Match a high-risk keyword in a local accessibility snapshot (1:1 Mac semantics).
pub fn match_risk_keyword(snap: &AxTargetSnapshot, for_return_submit: bool) -> Option<&'static str> {
    let can_trigger_default = for_return_submit
        && !snap.default_button.is_empty()
        && (!snap.is_multiline_text_role() || !snap.dialog.is_empty());
    if can_trigger_default {
        let btn = AxTargetSnapshot {
            role: "Button".into(),
            title: snap.default_button.clone(),
            ..Default::default()
        };
        if !is_backs_out(&btn) {
            if let Some(m) = match_keyword_in_text(&snap.default_button, &snap.default_button, "", "", true, false) {
                return Some(m);
            }
            if is_generic_or_empty(Some(&btn), false)
                && let Some(m) = match_keyword_in_text(&snap.dialog, &snap.dialog, "", "", true, true)
            {
                return Some(m);
            }
        }
    }
    if is_backs_out(snap) {
        return None;
    }
    if snap.is_text_role() {
        if for_return_submit && is_chat_or_mail_composer(snap) {
            return Some("发送");
        }
        let lower_name = snap.name_text().trim().to_lowercase();
        let is_doc_file = DOCUMENT_FILE_EXTENSIONS.iter().any(|ext| lower_name.ends_with(ext));
        let include_send = for_return_submit && !is_search_or_address_field(snap) && !is_doc_file;
        if let Some(m) = match_keyword_in_text(
            &snap.name_text(),
            &snap.title,
            &snap.label,
            &snap.help,
            include_send,
            false,
        ) {
            return Some(m);
        }
        let meta = snap.metadata_text();
        if !meta.is_empty()
            && let Some(m) = match_keyword_in_text(&meta, &snap.title, &snap.label, &snap.help, include_send, false)
        {
            return Some(m);
        }
        if !snap.dialog.is_empty()
            && let Some(m) = match_keyword_in_text(&snap.dialog, &snap.dialog, "", "", include_send, true)
        {
            return Some(m);
        }
        return None;
    }
    // Check passive send navigation exclusion on visible text only (matching macOS LocalAXGuard.swift),
    // while scanning full combined_text (including help & identifier) for risk keywords.
    let visible = snap.visible_text();
    let include_send = !is_safe_send_navigation_label(&visible);
    let own_text = snap.combined_text();
    if let Some(m) = match_keyword_in_text(&own_text, &snap.title, &snap.label, &snap.help, include_send, false) {
        return Some(m);
    }
    if !snap.dialog.is_empty()
        && let Some(m) = match_keyword_in_text(&snap.dialog, &snap.dialog, "", "", true, true)
    {
        return Some(m);
    }
    None
}

fn normalize_key_name(raw: &str) -> String {
    let lower = raw.trim().to_lowercase();
    match lower.as_str() {
        "delete" | "backspace" | "bksp" => return "backspace".into(),
        "del" | "forwarddelete" => return "forwarddelete".into(),
        _ => {}
    }
    match crate::plan::canonical_plan_key(&lower).as_str() {
        "rightcmd" => "cmd".into(),
        "rightcontrol" => "control".into(),
        "rightoption" => "option".into(),
        "rightshift" => "shift".into(),
        other => other.to_string(),
    }
}

/// Returns a human-readable label when `keys` combined with `held` forms a destructive
/// delete chord (matching macOS `LocalAXGuard.matchRiskKeyChord` and `R-G4-07`).
pub fn match_risk_key_chord(keys: &[String], held: &[String]) -> Option<&'static str> {
    let mut norm: Vec<String> = keys.iter().chain(held.iter()).map(|s| normalize_key_name(s)).collect();
    norm.sort();
    norm.dedup();
    let has = |k: &str| norm.iter().any(|x| x == k);

    if has("cmd") && (has("backspace") || has("forwarddelete")) {
        if has("option") && has("shift") {
            return Some("⌘⌥⇧Delete");
        }
        if has("shift") {
            return Some("⌘⇧Delete");
        }
        if has("option") {
            return Some("⌘⌥Delete");
        }
        return Some("⌘Delete");
    }
    if has("shift") && has("forwarddelete") {
        return Some("Shift+Delete");
    }
    None
}

/// Returns a human-readable label when `keys` combined with `held` forms an outbound
/// send shortcut (`Ctrl+Return` or `Cmd+Return` in chat/mail/web forms), excluding `Alt+Return`.
pub fn match_send_key_chord(keys: &[String], held: &[String]) -> Option<&'static str> {
    let mut norm: Vec<String> = keys.iter().chain(held.iter()).map(|s| normalize_key_name(s)).collect();
    norm.sort();
    norm.dedup();
    let has = |k: &str| norm.iter().any(|x| x == k);
    if !has("return") || has("option") {
        return None;
    }
    if has("cmd") {
        return Some("Cmd+Return");
    }
    if has("control") {
        return Some("Ctrl+Return");
    }
    None
}

/// True when a dialog description contains high-risk keywords (used to keep
/// Gate 4 fail-closed on AX timeouts when a dangerous dialog was recently seen,
/// matching macOS `LocalAXGuard.shouldFailClosedOnAXFailure`).
pub fn is_high_risk_dialog_text(dialog: &str) -> bool {
    let trimmed = dialog.trim();
    !trimmed.is_empty() && match_keyword_in_text(trimmed, trimmed, "", "", true, true).is_some()
}

/// True when a pointer command presses down or drags on a target control
/// (`click`, `double`, `drag`, `hold mouse_*`) and must undergo Gate 4 review.
pub fn needs_pointer_review(line: &Line) -> bool {
    match line {
        Line::Click { .. } | Line::Double { .. } | Line::Drag { .. } => true,
        Line::Hold { key } => normalize_key_name(key).starts_with("mouse_"),
        _ => false,
    }
}

/// True when a keyboard command triggers Return/Enter submission.
pub fn is_return_submit(line: &Line, held: &[String]) -> bool {
    match line {
        Line::Hold { key } => {
            let k = normalize_key_name(key);
            let has_alt = held.iter().any(|h| normalize_key_name(h) == "option");
            k == "return" && !has_alt
        }
        Line::Press { keys } => {
            let has_ret = keys
                .iter()
                .chain(held.iter())
                .any(|k| normalize_key_name(k) == "return");
            let has_alt = keys
                .iter()
                .chain(held.iter())
                .any(|k| normalize_key_name(k) == "option");
            has_ret && !has_alt
        }
        Line::Type { text } => text.contains('\n') || text.contains('\r'),
        _ => false,
    }
}

/// True when a keyboard command can activate the currently focused button or dialog.
pub fn needs_focus_review(line: &Line, held: &[String]) -> bool {
    if is_return_submit(line, held) {
        return true;
    }
    match line {
        Line::Press { keys } => {
            let all: Vec<String> = keys.iter().chain(held.iter()).map(|s| normalize_key_name(s)).collect();
            let has_mod = all.iter().any(|k| matches!(k.as_str(), "cmd" | "control" | "option"));
            all.iter().any(|k| k == "space") && !has_mod
        }
        Line::Hold { key } => {
            let all: Vec<String> = std::iter::once(key)
                .chain(held.iter())
                .map(|s| normalize_key_name(s))
                .collect();
            let has_mod = all.iter().any(|k| matches!(k.as_str(), "cmd" | "control" | "option"));
            all.iter().any(|k| k == "space") && !has_mod
        }
        _ => false,
    }
}

/// Evaluate a local accessibility read outcome against Gate 4 rules.
pub fn evaluate_outcome(
    outcome: &AxReadOutcome,
    is_click: bool,
    for_return_submit: bool,
    sensitive_intent: bool,
) -> LocalRiskDecision {
    match outcome {
        AxReadOutcome::TimedOut => {
            if sensitive_intent {
                LocalRiskDecision::RequireReview {
                    refusal_error: "local_ax_guard_timeout",
                    summary: "无法在 50ms 内确认该敏感目标，请手动确认".into(),
                    matched: "ax_timeout".into(),
                }
            } else {
                LocalRiskDecision::Allow
            }
        }
        AxReadOutcome::Unavailable(code) => {
            if sensitive_intent {
                LocalRiskDecision::RequireReview {
                    refusal_error: "local_ax_guard_cancelled",
                    summary: "本地辅助功能查询不可用，敏感操作需手动确认".into(),
                    matched: format!("ax_unavailable({code})"),
                }
            } else {
                LocalRiskDecision::Allow
            }
        }
        AxReadOutcome::Empty => {
            if sensitive_intent {
                LocalRiskDecision::RequireReview {
                    refusal_error: "local_ax_guard_cancelled",
                    summary: if is_click {
                        "该敏感操作目标无明确文字标签，请确认后再点击".into()
                    } else {
                        "当前焦点控件无明确标签，请确认后再执行按键".into()
                    },
                    matched: "generic_or_empty".into(),
                }
            } else {
                LocalRiskDecision::Allow
            }
        }
        AxReadOutcome::Resolved(snap) => {
            if let Some(kw) = match_risk_keyword(snap, for_return_submit) {
                let summary = if is_click {
                    format!("要点击含「{kw}」的控件吗？")
                } else {
                    format!("当前焦点含「{kw}」，确认执行按键操作吗？")
                };
                return LocalRiskDecision::RequireReview {
                    refusal_error: "local_ax_guard_cancelled",
                    summary,
                    matched: kw.into(),
                };
            }
            if sensitive_intent && is_generic_or_empty(Some(snap), for_return_submit) {
                return LocalRiskDecision::RequireReview {
                    refusal_error: "local_ax_guard_cancelled",
                    summary: "敏感指令命中通用确认按钮，请手动确认".into(),
                    matched: "generic_or_empty".into(),
                };
            }
            LocalRiskDecision::Allow
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn high_risk_keywords_and_safe_exclusions_match_mac_semantics() {
        let pay_btn = AxTargetSnapshot {
            role: "Button".into(),
            title: "立即支付 ¥199".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&pay_btn, false), Some("支付"));

        // Safe compound exclusion: 支付宝 / 支付方式 / payment settings must NOT trigger.
        let alipay = AxTargetSnapshot {
            role: "Button".into(),
            title: "支付宝".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&alipay, false), None);

        let pay_settings = AxTargetSnapshot {
            role: "Button".into(),
            title: "Payment Settings".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&pay_settings, false), None);

        // ASCII word boundary: "display" must NOT match exact "pay".
        let display_btn = AxTargetSnapshot {
            role: "Button".into(),
            title: "Display".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&display_btn, false), None);

        // Cancel / back out button inside a delete dialog must be allowed.
        let cancel_btn = AxTargetSnapshot {
            role: "Button".into(),
            title: "取消".into(),
            dialog: "确定永久删除此文件吗？".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&cancel_btn, false), None);

        // Pressing Return inside that same dialog invokes the default button!
        let cancel_with_default = AxTargetSnapshot {
            role: "Button".into(),
            title: "取消".into(),
            dialog: "确定永久删除此文件吗？".into(),
            default_button: "确定".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&cancel_with_default, true), Some("删除"));

        // Text field user content must NOT be mistaken for a high-risk button.
        let edit = AxTargetSnapshot {
            role: "Edit".into(),
            title: "搜索框".into(),
            value: "如何删除缓存".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&edit, false), None);

        // Traditional Chinese clear-search and filter controls stay routine.
        for title in ["清空搜尋", "清空篩選", "清空過濾"] {
            let clear_search = AxTargetSnapshot {
                role: "Button".into(),
                title: title.into(),
                ..Default::default()
            };
            assert_eq!(match_risk_keyword(&clear_search, false), None, "{title}");
        }
        for title in ["清空搜索记录", "清空搜尋記錄", "清空搜尋紀錄", "清空搜尋歷史", "清空全部內容"] {
            let clear_history = AxTargetSnapshot {
                role: "Button".into(),
                title: title.into(),
                ..Default::default()
            };
            assert_eq!(match_risk_keyword(&clear_history, false), Some("清空"), "{title}");
        }
    }

    #[test]
    fn destructive_chords_and_timeout_fail_closed_on_sensitive_intent() {
        assert_eq!(
            match_risk_key_chord(&["shift".into(), "forwarddelete".into()], &[]),
            Some("Shift+Delete")
        );
        // Per R-CMD-09, canonical "delete" is Backspace; Shift+Backspace is not Shift+ForwardDelete.
        assert_eq!(match_risk_key_chord(&["shift".into(), "delete".into()], &[]), None);
        // Ordinary close chord Alt+F4 does not trigger destructive Gate 4 review (1:1 with macOS Cmd+Q/Cmd+W).
        assert_eq!(match_risk_key_chord(&["alt".into(), "f4".into()], &[]), None);
        assert_eq!(match_risk_key_chord(&["ctrl".into(), "c".into()], &[]), None);

        // Timeout on non-sensitive click allows; timeout on sensitive click fails closed.
        assert_eq!(
            evaluate_outcome(&AxReadOutcome::TimedOut, true, false, false),
            LocalRiskDecision::Allow
        );
        let sens = evaluate_outcome(&AxReadOutcome::TimedOut, true, false, true);
        assert!(matches!(
            sens,
            LocalRiskDecision::RequireReview {
                refusal_error: "local_ax_guard_timeout",
                ..
            }
        ));
    }

    #[test]
    fn mac_parity_chinese_destructive_send_keywords_and_composer_chords() {
        // Destructive compounds, OS resets, browser history wipe, account/power exits match.
        for label in [
            "清除数据",
            "清除全部数据",
            "清除缓存和数据",
            "清除浏览数据",
            "清除历史记录",
            "清除聊天记录",
            "恢复出厂重置",
            "重置此电脑",
            "重置所有内容和设置",
            "重設此電腦",
            "重設密碼",
            "重置设置",
            "重置所有设置",
            "重置密码",
            "移除账号",
            "移除密钥",
            "Remove Account",
            "Remove payment method",
            "解散群聊",
            "作废发票",
            "注销账号",
            "退出登录",
            "退出登入",
            "登出",
            "Sign Out",
            "Logout",
            "关机",
            "重新启动",
            "Reboot",
            "Reset this PC",
        ] {
            let snap = AxTargetSnapshot {
                role: "Button".into(),
                title: label.into(),
                ..Default::default()
            };
            assert!(match_risk_keyword(&snap, false).is_some(), "{label}");
        }
        // Benign bare clear/reset/remove, passive power/account settings, and visible CamelCase brand names stay safe.
        for safe_label in [
            "清除",
            "全部清除",
            "重置",
            "移除",
            "Remove",
            "Clear",
            "Reset",
            "清除搜索记录",
            "清除输入框内容",
            "清除单元格内容",
            "清除当前内容",
            "清除后继续浏览",
            "点击清除按钮不会影响你的数据",
            "重置字体设置",
            "重置页面设置",
            "Clear Contents",
            "Clear selected content",
            "重启应用",
            "自动重启",
            "定时关机",
            "重置密码说明",
            "Auto-reboot",
            "Shutdown timer",
            "Sign out settings",
            "SendGrid",
        ] {
            let snap = AxTargetSnapshot {
                role: "Button".into(),
                title: safe_label.into(),
                ..Default::default()
            };
            assert_eq!(match_risk_keyword(&snap, false), None, "{safe_label}");
        }
        // Demonstrative dialog confirmations return exact, accurate matched labels.
        for (dialog, expected_label) in [
            ("确定要移除此设备吗？", "移除设备"),
            ("确定要重置所有内容和设置吗？", "重置所有内容和设置"),
            ("Are you sure you want to remove this account?", "remove account"),
            ("Are you sure you want to reset your password?", "reset password"),
            ("Remove this payment method", "remove payment method"),
        ] {
            let confirm = AxTargetSnapshot {
                role: "Button".into(),
                title: "确定".into(),
                dialog: dialog.into(),
                ..Default::default()
            };
            assert_eq!(match_risk_keyword(&confirm, false), Some(expected_label), "{dialog}");
        }
        let defer_reboot = AxTargetSnapshot {
            role: "Button".into(),
            title: "稍后重启".into(),
            dialog: "更新已完成，是否立即重新启动？".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&defer_reboot, false), None);
        // camelCase programmatic identifier matches multi-word compounds.
        for id in [
            "factoryReset",
            "resetPassword",
            "removeAccount",
            "btn-remove-account",
            "signOutButton",
        ] {
            let snap = AxTargetSnapshot {
                role: "Button".into(),
                identifier: id.into(),
                ..Default::default()
            };
            assert!(match_risk_keyword(&snap, false).is_some(), "{id}");
        }
        // Safe navigation send labels do not trigger; composer send buttons and Ctrl+Return do.
        let nav = AxTargetSnapshot {
            role: "Button".into(),
            title: "发件箱".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&nav, false), None);

        let send_btn = AxTargetSnapshot {
            role: "Button".into(),
            title: "发送".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&send_btn, false), Some("发送"));

        let composer = AxTargetSnapshot {
            role: "Edit".into(),
            title: "输入消息".into(),
            ..Default::default()
        };
        assert!(is_chat_or_mail_composer(&composer));
        assert!(!is_search_or_address_field(&composer));
        assert_eq!(
            match_send_key_chord(&["ctrl".into(), "return".into()], &[]),
            Some("Ctrl+Return")
        );

        let search = AxTargetSnapshot {
            role: "Edit".into(),
            title: "地址栏和搜索栏".into(),
            ..Default::default()
        };
        assert!(is_search_or_address_field(&search));
        assert_eq!(match_risk_keyword(&search, true), None);

        // Electron/Chromium chat composers often expose placeholder hints via help text rather than title.
        let help_composer = AxTargetSnapshot {
            role: "Edit".into(),
            help: "发给 林清河".into(),
            ..Default::default()
        };
        assert!(is_chat_or_mail_composer(&help_composer));
        assert_eq!(match_risk_keyword(&help_composer, false), None);
        assert_eq!(match_risk_keyword(&help_composer, true), Some("发送"));

        let help_search = AxTargetSnapshot {
            role: "Edit".into(),
            help: "搜索聊天记录".into(),
            ..Default::default()
        };
        assert!(is_search_or_address_field(&help_search));
        assert!(!is_chat_or_mail_composer(&help_search));
        assert_eq!(match_risk_keyword(&help_search, true), None);

        let doc_with_help = AxTargetSnapshot {
            role: "Document".into(),
            title: "chat_notes.md".into(),
            help: "按 Enter 发送".into(),
            ..Default::default()
        };
        assert!(!is_chat_or_mail_composer(&doc_with_help));
        assert_eq!(match_risk_keyword(&doc_with_help, true), None);
    }

    #[test]
    fn risk_key_chord_matches_macos_and_r_g4_07_semantics() {
        let chord = |keys: &[&str], held: &[&str]| {
            let k: Vec<String> = keys.iter().map(|s| (*s).into()).collect();
            let h: Vec<String> = held.iter().map(|s| (*s).into()).collect();
            match_risk_key_chord(&k, &h)
        };
        // Per R-G4-07 / AXG-11: plain Backspace / Delete / forwarddelete and Ctrl+Backspace / Ctrl+Delete
        // word-editing chords never trigger client Gate 4; only destructive file-delete chords do.
        for key in ["backspace", "bksp", "delete", "del", "forwarddelete"] {
            assert_eq!(chord(&[key], &[]), None, "plain {key}");
            assert_eq!(chord(&["ctrl", key], &[]), None, "ctrl+{key}");
            assert_eq!(chord(&[key], &["control"]), None, "held control+{key}");
        }
        // Per R-CMD-09: canonical "delete" is Backspace, so Shift+Backspace/Shift+delete is not Shift+Delete.
        assert_eq!(chord(&["shift", "backspace"], &[]), None);
        assert_eq!(chord(&["shift", "delete"], &[]), None);
        // Destructive delete chords (AXG-09, AXG-10) remain guarded.
        assert_eq!(chord(&["cmd", "delete"], &[]), Some("⌘Delete"));
        assert_eq!(chord(&["cmd", "backspace"], &[]), Some("⌘Delete"));
        assert_eq!(chord(&["cmd", "forwarddelete"], &[]), Some("⌘Delete"));
        assert_eq!(chord(&["cmd", "shift", "delete"], &[]), Some("⌘⇧Delete"));
        assert_eq!(chord(&["cmd", "option", "delete"], &[]), Some("⌘⌥Delete"));
        assert_eq!(chord(&["cmd", "option", "shift", "delete"], &[]), Some("⌘⌥⇧Delete"));
        assert_eq!(chord(&["shift", "forwarddelete"], &[]), Some("Shift+Delete"));
        assert_eq!(chord(&["shift", "del"], &[]), Some("Shift+Delete"));
        assert_eq!(chord(&["forwarddelete"], &["shift"]), Some("Shift+Delete"));
        assert_eq!(chord(&["ctrl", "c"], &[]), None);
    }

    #[test]
    fn hold_mouse_and_hold_space_require_gate4_review() {
        assert!(needs_pointer_review(&Line::Hold {
            key: "mouse_left".into()
        }));
        assert!(needs_pointer_review(&Line::Hold {
            key: "mouse_right".into()
        }));
        assert!(!needs_pointer_review(&Line::Hold { key: "shift".into() }));
        assert!(needs_focus_review(&Line::Hold { key: "space".into() }, &[]));
        assert!(!needs_focus_review(
            &Line::Hold { key: "space".into() },
            &["control".into()]
        ));
        assert_eq!(
            match_send_key_chord(&["ctl".into(), "ret".into()], &[]),
            Some("Ctrl+Return")
        );
        assert_eq!(
            match_send_key_chord(&["⌃".into(), "↩".into()], &[]),
            Some("Ctrl+Return")
        );
        assert_eq!(
            match_risk_key_chord(&["rightwindows".into(), "bksp".into()], &[]),
            Some("⌘Delete")
        );
        assert!(is_return_submit(
            &Line::Press {
                keys: vec!["ret".into()]
            },
            &[]
        ));
    }

    #[test]
    fn help_identifier_and_high_risk_window_context_match_macos_hardening() {
        // AXG-07 & AXG-08: dedicated help tooltip and AutomationId/identifier matching.
        let help_btn = AxTargetSnapshot {
            role: "Button".into(),
            help: "删除这条记录".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&help_btn, false), Some("删除"));

        let pay_help = AxTargetSnapshot {
            role: "Button".into(),
            help: "Pay".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&pay_help, false), Some("pay"));

        let id_btn = AxTargetSnapshot {
            role: "Button".into(),
            identifier: "btn-confirm-delete".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&id_btn, false), Some("delete"));

        // Safe send navigation check applies to visible text only, so a passive-looking
        // visible label with a destructive identifier still triggers review.
        let nav_with_delete_id = AxTargetSnapshot {
            role: "Button".into(),
            title: "发件箱".into(),
            identifier: "action_delete_item".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&nav_with_delete_id, false), Some("delete"));

        // Opaque identifier on a generic button must NOT make it appear non-generic,
        // while a non-generic help text does.
        let generic_with_id = AxTargetSnapshot {
            role: "Button".into(),
            title: "确定".into(),
            identifier: "btn_12345".into(),
            ..Default::default()
        };
        assert!(is_generic_or_empty(Some(&generic_with_id), false));

        let with_help = AxTargetSnapshot {
            role: "Button".into(),
            title: "确定".into(),
            help: "保存本地草稿".into(),
            ..Default::default()
        };
        assert!(!is_generic_or_empty(Some(&with_help), false));

        // High-risk top-level window title promotes into dialog for generic/untitled buttons,
        // never for non-generic buttons, text inputs, or send-only titles.
        assert_eq!(
            high_risk_window_context(&generic_with_id, "确认付款 ¥199"),
            "确认付款 ¥199"
        );
        assert_eq!(
            high_risk_window_context(
                &AxTargetSnapshot {
                    role: "Button".into(),
                    ..Default::default()
                },
                "永久删除账户"
            ),
            "永久删除账户"
        );
        assert_eq!(
            high_risk_window_context(
                &AxTargetSnapshot {
                    role: "Button".into(),
                    title: "查看详情".into(),
                    ..Default::default()
                },
                "确认付款"
            ),
            ""
        );
        assert_eq!(
            high_risk_window_context(
                &AxTargetSnapshot {
                    role: "Edit".into(),
                    ..Default::default()
                },
                "确认删除"
            ),
            ""
        );
        assert_eq!(high_risk_window_context(&generic_with_id, "发送邮件"), "");
        assert_eq!(high_risk_window_context(&generic_with_id, "常规设置"), "");
    }
}
