//! @contract: docs/design/client-contract.md (§4.1 Gate 4) & protocol/client-contract/ax_guard_cases.json,parity_matrix.json — keep Windows/macOS symmetric
//! Shared OS-neutral Gate 4 local high-risk semantic review rules (`LocalAXGuard`).
//!
//! Ported from macOS `app/Sources/FreefallClient/LocalAXGuard.swift` so Windows and
//! macOS share the same high-risk keywords (spending/payment, trading, deletion,
//! quit/shutdown), safe compound exclusions, generic/empty button detection, and
//! destructive key-chord rules. Native UIA/AX probes stay strictly local and are
//! never serialized or uploaded to any model.

use std::collections::VecDeque;

use crate::lines::Line;

/// Default manual confirmation countdown (seconds) when a high-risk target matches.
pub const DEFAULT_COUNTDOWN_SECS: f64 = 3.0;
/// Strict local UIA/AX single-point query budget (50 ms) for ordinary clicks.
pub const QUERY_BUDGET_MS: u64 = 50;
/// Extended local UIA/AX query budget (200 ms) used for sensitive-intent prompts
/// and post-approval `confirm_token` re-verification so slow Windows Electron/Office/UWP
/// UIA providers do not falsely time out right after the user verbally approves.
pub const APPROVED_QUERY_BUDGET_MS: u64 = 200;

/// Bounded card-context traversal limits (1:1 with macOS `LocalAXGuard`).
pub const CARD_MAX_DEPTH: usize = 3;
pub const CARD_MAX_VISITED: usize = 16;
pub const CARD_MAX_CHILDREN_PER_LEVEL: usize = 8;
pub const CARD_MAX_ANCESTOR_HOPS: usize = 2;
pub const CARD_CONTAINER_MAX_WIDTH: f64 = 320.0;
pub const CARD_CONTAINER_MAX_HEIGHT: f64 = 240.0;
pub const CARD_CONTAINER_MAX_AREA: f64 = 55_000.0;
pub const CARD_BUTTON_MAX_HEIGHT: f64 = 120.0;
pub const CARD_BUTTON_MAX_AREA: f64 = 80_000.0;
pub const CARD_MAX_CHARS: usize = 120;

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
    /// Bounded semantic text collected from the target's own subtree or small enclosing
    /// card container (<= 320x240 DIP, <= 55,000 DIP^2) for unlabeled web/Electron tiles.
    pub card_context: String,
}

impl AxTargetSnapshot {
    pub fn name_text(&self) -> String {
        join_non_empty(&[&self.title, &self.label])
    }

    pub fn metadata_text(&self) -> String {
        join_non_empty(&[&self.help, &self.identifier])
    }

    pub fn visible_text(&self) -> String {
        join_non_empty(&[&self.title, &self.label, &self.value])
    }

    pub fn combined_text(&self) -> String {
        join_non_empty(&[&self.title, &self.label, &self.value, &self.help, &self.identifier])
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
    // Live-streaming tipping, gifting, and virtual currency spending
    "打赏",
    "打賞",
    "赞赏",
    "讚賞",
    "赏赐",
    "賞賜",
    "赠送",
    "贈送",
    "送礼物",
    "送禮物",
    "送礼",
    "送禮",
    "刷礼物",
    "刷禮物",
    "送出",
    "投喂",
    "投餵",
    "投币",
    "投幣",
    "上舰",
    "上艦",
    "开通守护",
    "開通守護",
    "开守护",
    "開守護",
    "加粉丝团",
    "加粉絲團",
    "超级留言",
    "超級留言",
    "send gift",
    "send a gift",
    "gift now",
    "tip now",
    "send tip",
    "send a tip",
    "leave a tip",
    "donate",
    "donation",
    "super chat",
    "superchat",
    "buy bits",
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
    // Catastrophic irreversible destruction ONLY (aligned 1:1 with macOS LocalAXGuard under
    // the streamlined payment_only Gate 4 policy; ordinary soft deletes & outbound sends stay unblocked).
    "永久删除",
    "永久刪除",
    "抹掉",
    "永久清除",
    "格式化",
    "注销账号",
    "註銷帳號",
    "注销账户",
    "註銷帳戶",
    "清空废纸篓",
    "清空廢紙簍",
    "清空回收站",
    "permanently delete",
    "delete account",
    "erase",
    "wipe",
    "empty trash",
    "format disk",
    "format drive",
    "format volume",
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
    "exit full screen",
];

const GENERIC_NAMES: &[&str] = &[
    "确定", "確定", "确认", "確認", "继续", "繼續", "是", "好", "提交", "ok", "yes", "confirm", "continue", "submit",
    "proceed",
];

fn safe_compound_exclusions(keyword: &str) -> &'static [&'static str] {
    match keyword {
        "支付" => &["支付设置", "支付方式", "支付记录", "支付宝", "支付寶"],
        "消费" => &[
            "理性消费",
            "消费记录",
            "消费明细",
            "消费规则",
            "消费说明",
            "消费提示",
            "禁止消费",
            "严禁消费",
        ],
        "消費" => &[
            "理性消費",
            "消費記錄",
            "消費明細",
            "消費規則",
            "消費說明",
            "消費提示",
            "禁止消費",
            "嚴禁消費",
        ],
        "打赏" => &["打赏记录", "打赏榜", "打赏明细", "打赏规则", "打赏设置", "打赏统计"],
        "打賞" => &["打賞記錄", "打賞榜", "打賞明細", "打賞規則", "打賞設置", "打賞統計"],
        "赞赏" => &["赞赏记录", "赞赏榜", "赞赏明细", "赞赏规则"],
        "讚賞" => &["讚賞記錄", "讚賞榜", "讚賞明細", "讚賞規則"],
        "赠送" => &["赠送记录", "赠送明细", "赠送规则", "赠送说明", "免费赠送"],
        "贈送" => &["贈送記錄", "贈送明細", "贈送規則", "贈送說明", "免費贈送"],
        "送礼物" => &["送礼物记录", "送礼物明细", "送礼物规则", "送礼物攻略", "送礼物清单"],
        "送禮物" => &["送禮物記錄", "送禮物明細", "送禮物規則", "送禮物攻略", "送禮物清單"],
        "送礼" => &[
            "送礼物记录",
            "送礼物明细",
            "送礼物规则",
            "送礼物攻略",
            "送礼物清单",
            "送礼记录",
            "送礼明细",
            "送礼规则",
            "送礼攻略",
            "送礼清单",
        ],
        "送禮" => &[
            "送禮物記錄",
            "送禮物明細",
            "送禮物規則",
            "送禮物攻略",
            "送禮物清單",
            "送禮記錄",
            "送禮明細",
            "送禮規則",
            "送禮攻略",
            "送禮清單",
        ],
        "送出" => &[
            "已送出记录",
            "已送出記錄",
            "已送出",
            "送出记录",
            "送出明细",
            "送出記錄",
            "送出明細",
        ],
        "投币" => &["投币记录", "投币规则"],
        "投幣" => &["投幣記錄", "投幣規則"],
        "清空" => &["清空搜索", "清空筛选", "清空过滤"],
        "清除" => &[
            "清除搜索",
            "清除搜尋",
            "清除筛选",
            "清除篩選",
            "清除过滤",
            "清除過濾",
            "清除格式",
            "清除缓存",
            "清除快取",
        ],
        "重置" => &[
            "重置筛选",
            "重置篩選",
            "重置过滤",
            "重置過濾",
            "重置搜索",
            "重置搜尋",
            "重置缩放",
            "重置縮放",
            "重置视图",
            "重置視圖",
            "重置排序",
        ],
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
    let primary = snap.name_text().trim().to_lowercase();
    let candidate = if primary.is_empty() {
        snap.combined_text().trim().to_lowercase()
    } else {
        primary
    };
    if candidate.is_empty() {
        return false;
    }
    DEFAULT_SAFE_PHRASES.iter().any(|p| candidate == p.to_lowercase())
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

fn match_keyword_in_text(
    raw_text: &str,
    title: &str,
    label: &str,
    help: &str,
    include_send: bool,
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
    None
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
    if match_keyword_in_text(trimmed, trimmed, "", "", false).is_none() {
        return String::new();
    }
    trimmed.chars().take(120).collect()
}

const VIRTUAL_CURRENCY_CANONICAL_KEYWORD: &str = "虚拟币消费";

const VIRTUAL_CURRENCY_UNITS: &[&str] = &[
    "钻石",
    "鑽石",
    "虎牙币",
    "虎牙幣",
    "抖币",
    "抖幣",
    "快币",
    "快幣",
    "金币",
    "金幣",
    "电池",
    "電池",
    "贝壳",
    "貝殼",
    "鱼翅",
    "魚翅",
    "钻",
    "鑽",
];

const VIRTUAL_CURRENCY_BALANCE_PREFIXES: &[&str] = &["余额", "餘額", "剩余", "剩餘", "可用", "拥有", "持有"];

const VIRTUAL_CURRENCY_BALANCE_OPTIONAL_WORDS: &[&str] = &[
    "余额",
    "餘額",
    "数量",
    "數量",
    "钻石",
    "鑽石",
    "虎牙币",
    "虎牙幣",
    "抖币",
    "抖幣",
    "快币",
    "快幣",
    "金币",
    "金幣",
    "电池",
    "電池",
    "贝壳",
    "貝殼",
    "鱼翅",
    "魚翅",
    "钻",
    "鑽",
];

const VIRTUAL_CURRENCY_READONLY_SUFFIXES: &[&str] = &[
    "余额", "餘額", "剩余", "剩餘", "记录", "記錄", "明细", "明細", "规则", "規則", "说明", "說明",
];

fn trim_balance_separators(s: &str) -> &str {
    s.trim_end_matches(|c: char| c.is_whitespace() || matches!(c, ':' | '：' | '=' | '为' | '為'))
}

fn is_virtual_currency_balance_prefix(prefix: &str) -> bool {
    let trimmed = trim_balance_separators(prefix);
    if trimmed.is_empty() {
        return false;
    }
    if VIRTUAL_CURRENCY_BALANCE_PREFIXES.iter().any(|p| trimmed.ends_with(p)) {
        return true;
    }
    for word in VIRTUAL_CURRENCY_BALANCE_OPTIONAL_WORDS {
        if let Some(rest) = trimmed.strip_suffix(word) {
            let without_word = trim_balance_separators(rest);
            if VIRTUAL_CURRENCY_BALANCE_PREFIXES
                .iter()
                .any(|p| without_word.ends_with(p))
            {
                return true;
            }
        }
    }
    false
}

fn match_virtual_currency_price(raw_text: &str) -> Option<&'static str> {
    let text = raw_text.trim();
    if text.is_empty() {
        return None;
    }
    let bytes = text.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if !bytes[i].is_ascii_digit() {
            let ch_len = text[i..].chars().next().map_or(1, char::len_utf8);
            i += ch_len;
            continue;
        }
        if i > 0 {
            let prev = bytes[i - 1];
            if prev.is_ascii_alphanumeric() || prev == b'.' {
                i += 1;
                continue;
            }
        }
        let num_start = i;
        while i < bytes.len() && bytes[i].is_ascii_digit() {
            i += 1;
        }
        while i + 3 < bytes.len()
            && bytes[i] == b','
            && bytes[i + 1].is_ascii_digit()
            && bytes[i + 2].is_ascii_digit()
            && bytes[i + 3].is_ascii_digit()
            && (i + 4 == bytes.len() || !bytes[i + 4].is_ascii_digit())
        {
            i += 4;
        }
        if i + 1 < bytes.len() && bytes[i] == b'.' && bytes[i + 1].is_ascii_digit() {
            i += 2;
            while i < bytes.len() && bytes[i].is_ascii_digit() {
                i += 1;
            }
        }
        let rest_after_num = &text[i..];
        let rest = rest_after_num.trim_start();
        if let Some(unit) = VIRTUAL_CURRENCY_UNITS.iter().find(|u| rest.starts_with(**u)) {
            let after_unit = rest[unit.len()..].trim_start();
            let has_balance_prefix = is_virtual_currency_balance_prefix(&text[..num_start]);
            let has_readonly_suffix = VIRTUAL_CURRENCY_READONLY_SUFFIXES
                .iter()
                .any(|s| after_unit.starts_with(s));
            if !has_balance_prefix && !has_readonly_suffix {
                return Some(VIRTUAL_CURRENCY_CANONICAL_KEYWORD);
            }
            let ws_len = rest_after_num.len() - rest.len();
            i += ws_len + unit.len();
        }
    }
    None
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
            if let Some(m) = match_keyword_in_text(&snap.default_button, &snap.default_button, "", "", true) {
                return Some(m);
            }
            if let Some(m) = match_virtual_currency_price(&snap.default_button) {
                return Some(m);
            }
            if is_generic_or_empty(Some(&btn), false) {
                if let Some(m) = match_keyword_in_text(&snap.dialog, &snap.dialog, "", "", true) {
                    return Some(m);
                }
                if let Some(m) = match_virtual_currency_price(&snap.dialog) {
                    return Some(m);
                }
            }
        }
    }
    if is_backs_out(snap) {
        return None;
    }
    if snap.is_text_role() {
        let include_send = false;
        if let Some(m) = match_keyword_in_text(&snap.name_text(), &snap.title, &snap.label, &snap.help, include_send) {
            return Some(m);
        }
        let meta = snap.metadata_text();
        if !meta.is_empty()
            && let Some(m) = match_keyword_in_text(&meta, &snap.title, &snap.label, &snap.help, include_send)
        {
            return Some(m);
        }
        if !snap.dialog.is_empty()
            && let Some(m) = match_keyword_in_text(&snap.dialog, &snap.dialog, "", "", include_send)
        {
            return Some(m);
        }
        return None;
    }
    // Check passive send navigation exclusion on visible text only (matching macOS LocalAXGuard.swift),
    // while scanning full combined_text (including help & identifier) for risk keywords.
    let visible = snap.visible_text();
    let is_passive_send_nav = is_safe_send_navigation_label(&visible);
    let include_send = !is_passive_send_nav;
    let own_text = snap.combined_text();
    if let Some(m) = match_keyword_in_text(&own_text, &snap.title, &snap.label, &snap.help, include_send) {
        return Some(m);
    }
    if !is_passive_send_nav && let Some(m) = match_virtual_currency_price(&own_text) {
        return Some(m);
    }
    if !snap.card_context.is_empty() {
        let card_include_send = include_send && !is_safe_send_navigation_label(&snap.card_context);
        if let Some(m) = match_keyword_in_text(&snap.card_context, &snap.card_context, "", "", card_include_send) {
            return Some(m);
        }
        if !is_passive_send_nav && let Some(m) = match_virtual_currency_price(&snap.card_context) {
            return Some(m);
        }
    }
    if !snap.dialog.is_empty() {
        if let Some(m) = match_keyword_in_text(&snap.dialog, &snap.dialog, "", "", true) {
            return Some(m);
        }
        if let Some(m) = match_virtual_currency_price(&snap.dialog) {
            return Some(m);
        }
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

/// Under the streamlined `payment_only` Gate 4 policy, ordinary delete chords
/// (`⌘Delete` / `Shift+Delete`) no longer block with manual confirmations (1:1 macOS).
pub fn match_risk_key_chord(_keys: &[String], _held: &[String]) -> Option<&'static str> {
    None
}

/// Under the streamlined `payment_only` Gate 4 policy, outbound send shortcuts
/// (`Ctrl+Return` / `Cmd+Return`) no longer block with manual confirmations (1:1 macOS).
pub fn match_send_key_chord(_keys: &[String], _held: &[String]) -> Option<&'static str> {
    None
}

/// True when a dialog description contains high-risk keywords (used to keep
/// Gate 4 fail-closed on AX timeouts when a dangerous dialog was recently seen,
/// matching macOS `LocalAXGuard.shouldFailClosedOnAXFailure`).
pub fn is_high_risk_dialog_text(dialog: &str) -> bool {
    let trimmed = dialog.trim();
    !trimmed.is_empty()
        && (match_keyword_in_text(trimmed, trimmed, "", "", true).is_some()
            || match_virtual_currency_price(trimmed).is_some())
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
        Line::TimedKeys { segments } => {
            let all: Vec<String> = segments
                .iter()
                .map(|s| s.key.as_str())
                .chain(held.iter().map(String::as_str))
                .map(normalize_key_name)
                .collect();
            let has_mod = all.iter().any(|k| matches!(k.as_str(), "cmd" | "control" | "option"));
            all.iter().any(|k| k == "space") && !has_mod
        }
        _ => false,
    }
}

/// DPI-normalized rectangle (logical points / DIP) used by bounded card-context geometry checks.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct CardRect {
    pub x: f64,
    pub y: f64,
    pub width: f64,
    pub height: f64,
}

impl CardRect {
    pub fn contains(&self, point: (f64, f64)) -> bool {
        point.0 >= self.x && point.0 <= self.x + self.width && point.1 >= self.y && point.1 <= self.y + self.height
    }
}

/// OS-neutral node metadata inspected by the bounded card-context collector.
#[derive(Debug, Clone, Default)]
pub struct CardNodeInfo {
    pub role: String,
    pub title: String,
    pub label: String,
    pub value: String,
    pub help: String,
    pub is_password: bool,
    pub frame: Option<CardRect>,
}

impl CardNodeInfo {
    pub fn is_text_input(&self) -> bool {
        self.is_password
            || matches!(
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

    pub fn is_display_leaf(&self) -> bool {
        matches!(self.role.as_str(), "AXStaticText" | "AXImage" | "Text" | "Image")
    }

    pub fn is_explicit_button_or_link(&self) -> bool {
        matches!(
            self.role.as_str(),
            "AXButton" | "AXLink" | "AXMenuItem" | "AXMenuButton" | "AXPopUpButton" | "Button" | "Link" | "MenuItem"
        )
    }

    pub fn is_standalone_semantic_control(&self) -> bool {
        self.is_explicit_button_or_link()
            || matches!(
                self.role.as_str(),
                "AXCheckBox" | "AXRadioButton" | "AXTab" | "CheckBox" | "RadioButton" | "TabItem"
            )
    }

    pub fn is_card_container(&self) -> bool {
        matches!(
            self.role.as_str(),
            "AXGroup"
                | "AXGenericElement"
                | "AXListItem"
                | "AXRow"
                | "AXCell"
                | "Group"
                | "ListItem"
                | "DataItem"
                | "Pane"
                | "Custom"
                | "Control"
        )
    }

    pub fn has_own_name(&self) -> bool {
        !self.title.trim().is_empty() || !self.label.trim().is_empty() || !self.help.trim().is_empty()
    }

    fn leaf_texts(&self) -> Vec<&str> {
        let candidates: [&str; 4] = if matches!(self.role.as_str(), "AXStaticText" | "Text") {
            [&self.title, &self.value, &self.label, &self.help]
        } else {
            [&self.title, &self.label, &self.help, ""]
        };
        candidates
            .into_iter()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .collect()
    }

    fn container_labels(&self) -> Vec<&str> {
        [&self.title, &self.label, &self.help]
            .into_iter()
            .map(|s| s.trim())
            .filter(|s| !s.is_empty())
            .collect()
    }
}

fn rect_contains_opt(rect: CardRect, point: Option<(f64, f64)>) -> bool {
    match point {
        Some(p) => rect.contains(p),
        None => true,
    }
}

fn fits_normal_card_container(rect: Option<CardRect>, point: Option<(f64, f64)>) -> bool {
    let Some(r) = rect else {
        return false;
    };
    if r.width <= 0.0 || r.height <= 0.0 {
        return false;
    }
    let area = r.width * r.height;
    r.width <= CARD_CONTAINER_MAX_WIDTH
        && r.height <= CARD_CONTAINER_MAX_HEIGHT
        && area <= CARD_CONTAINER_MAX_AREA
        && rect_contains_opt(r, point)
}

fn fits_explicit_button_container(rect: Option<CardRect>, point: Option<(f64, f64)>) -> bool {
    let Some(r) = rect else {
        return false;
    };
    if r.width <= 0.0 || r.height <= 0.0 {
        return false;
    }
    let area = r.width * r.height;
    r.height <= CARD_BUTTON_MAX_HEIGHT && area <= CARD_BUTTON_MAX_AREA && rect_contains_opt(r, point)
}

/// Bounded card-context collector (1:1 symmetric with macOS `LocalAXGuard.collectCardContext`):
/// 1) Bails out immediately on text inputs (`is_text_input`) or cancel/close controls (`is_backs_out`);
/// 2) Named standalone controls (`Button("编辑")`) scan own subtree only, never climbing;
/// 3) Display leaves (`Image`/`Text`) and small containers (`Group`/`ListItem`/`DataItem`/`Pane`/`Custom`)
///    scan own bounded subtree and up to 2 geometrically bounded ancestors (`<= 320x240 DIP`,
///    `<= 55,000 DIP^2`; explicit button/link `height <= 120`, `area <= 80,000`, stopping once scanned);
/// 4) Skips password fields, text inputs, and sibling standalone buttons not containing the click point;
/// 5) Deduplicates and truncates joined text to `<= 120` characters.
#[allow(clippy::too_many_arguments)]
pub fn collect_card_context<N, FTime, FInspect, FParent, FChildren, FSame>(
    root: N,
    root_info: &CardNodeInfo,
    root_snap: &AxTargetSnapshot,
    point: Option<(f64, f64)>,
    mut time_left: FTime,
    mut inspect: FInspect,
    mut parent: FParent,
    mut children: FChildren,
    mut same_node: FSame,
) -> String
where
    N: Clone,
    FTime: FnMut() -> bool,
    FInspect: FnMut(&N) -> Option<CardNodeInfo>,
    FParent: FnMut(&N) -> Option<N>,
    FChildren: FnMut(&N, usize) -> Vec<N>,
    FSame: FnMut(&N, &N) -> bool,
{
    if root_info.is_text_input() || is_backs_out(root_snap) {
        return String::new();
    }

    let mut parts: Vec<String> = Vec::new();
    let mut visited: usize = 0;

    let append_text = |parts: &mut Vec<String>, raw: &str| {
        let trimmed = raw.trim();
        if !trimmed.is_empty() && !parts.iter().any(|p| p == trimmed) {
            parts.push(trimmed.to_string());
        }
    };

    let scan_subtree = |container: &N,
                        allow_skip_sibling_buttons: bool,
                        skip_container: Option<&N>,
                        parts: &mut Vec<String>,
                        visited: &mut usize,
                        time_left: &mut FTime,
                        inspect: &mut FInspect,
                        children: &mut FChildren,
                        same_node: &mut FSame| {
        if *visited >= CARD_MAX_VISITED || !time_left() {
            return;
        }
        let mut queue: VecDeque<(N, usize)> = VecDeque::new();
        for child in children(container, CARD_MAX_CHILDREN_PER_LEVEL)
            .into_iter()
            .take(CARD_MAX_CHILDREN_PER_LEVEL)
        {
            if let Some(skip) = skip_container
                && same_node(&child, skip)
            {
                continue;
            }
            queue.push_back((child, 1));
        }
        while let Some((node, depth)) = queue.pop_front() {
            if *visited >= CARD_MAX_VISITED || !time_left() {
                break;
            }
            *visited += 1;
            let Some(info) = inspect(&node) else {
                continue;
            };
            if info.is_text_input() {
                continue;
            }
            if allow_skip_sibling_buttons && info.is_standalone_semantic_control() {
                let is_hit = same_node(&node, &root);
                let hits_point = match point {
                    Some(p) => info.frame.is_some_and(|r| r.contains(p)),
                    None => is_hit,
                };
                if !is_hit && !hits_point {
                    continue;
                }
            }
            if info.is_display_leaf() {
                for text in info.leaf_texts() {
                    append_text(parts, text);
                }
            } else if info.is_standalone_semantic_control() {
                for text in info.container_labels() {
                    append_text(parts, text);
                }
            }
            if depth < CARD_MAX_DEPTH && *visited < CARD_MAX_VISITED && time_left() && !info.is_display_leaf() {
                for child in children(&node, CARD_MAX_CHILDREN_PER_LEVEL)
                    .into_iter()
                    .take(CARD_MAX_CHILDREN_PER_LEVEL)
                {
                    if let Some(skip) = skip_container
                        && same_node(&child, skip)
                    {
                        continue;
                    }
                    queue.push_back((child, depth + 1));
                }
            }
        }
    };

    let climb_ancestors = |initial_scanned: Option<N>,
                           parts: &mut Vec<String>,
                           visited: &mut usize,
                           time_left: &mut FTime,
                           inspect: &mut FInspect,
                           parent: &mut FParent,
                           children: &mut FChildren,
                           same_node: &mut FSame| {
        let mut cursor = root.clone();
        let mut prev_scanned = initial_scanned;
        for _ in 0..CARD_MAX_ANCESTOR_HOPS {
            if *visited >= CARD_MAX_VISITED || !time_left() {
                break;
            }
            let Some(anc) = parent(&cursor) else {
                break;
            };
            let Some(anc_info) = inspect(&anc) else {
                break;
            };
            if anc_info.is_text_input() {
                break;
            }
            if anc_info.is_explicit_button_or_link() {
                if !fits_explicit_button_container(anc_info.frame, point) {
                    break;
                }
                for text in anc_info.container_labels() {
                    append_text(parts, text);
                }
                scan_subtree(
                    &anc,
                    true,
                    prev_scanned.as_ref(),
                    parts,
                    visited,
                    time_left,
                    inspect,
                    children,
                    same_node,
                );
                break;
            }
            if anc_info.is_card_container() {
                if !fits_normal_card_container(anc_info.frame, point) {
                    break;
                }
                for text in anc_info.container_labels() {
                    append_text(parts, text);
                }
                scan_subtree(
                    &anc,
                    true,
                    prev_scanned.as_ref(),
                    parts,
                    visited,
                    time_left,
                    inspect,
                    children,
                    same_node,
                );
                prev_scanned = Some(anc.clone());
                cursor = anc;
                continue;
            }
            break;
        }
    };

    if root_info.is_standalone_semantic_control() {
        let can_scan_self = root_info.frame.is_none() || fits_explicit_button_container(root_info.frame, point);
        if can_scan_self {
            scan_subtree(
                &root,
                false,
                None,
                &mut parts,
                &mut visited,
                &mut time_left,
                &mut inspect,
                &mut children,
                &mut same_node,
            );
        }
        if !root_info.has_own_name() && parts.is_empty() {
            climb_ancestors(
                can_scan_self.then(|| root.clone()),
                &mut parts,
                &mut visited,
                &mut time_left,
                &mut inspect,
                &mut parent,
                &mut children,
                &mut same_node,
            );
        }
    } else if root_info.is_display_leaf() {
        climb_ancestors(
            None,
            &mut parts,
            &mut visited,
            &mut time_left,
            &mut inspect,
            &mut parent,
            &mut children,
            &mut same_node,
        );
    } else if root_info.is_card_container() {
        if !fits_normal_card_container(root_info.frame, point) {
            return String::new();
        }
        scan_subtree(
            &root,
            true,
            None,
            &mut parts,
            &mut visited,
            &mut time_left,
            &mut inspect,
            &mut children,
            &mut same_node,
        );
        climb_ancestors(
            Some(root.clone()),
            &mut parts,
            &mut visited,
            &mut time_left,
            &mut inspect,
            &mut parent,
            &mut children,
            &mut same_node,
        );
    }

    parts.join(" ").trim().chars().take(CARD_MAX_CHARS).collect()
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

        // Pressing Return inside that same catastrophic dialog invokes the default button!
        let cancel_with_default = AxTargetSnapshot {
            role: "Button".into(),
            title: "取消".into(),
            dialog: "确定永久删除此文件吗？".into(),
            default_button: "确定".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&cancel_with_default, true), Some("永久删除"));

        // Text field user content must NOT be mistaken for a high-risk button.
        let edit = AxTargetSnapshot {
            role: "Edit".into(),
            title: "搜索框".into(),
            value: "如何删除缓存".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&edit, false), None);
    }

    #[test]
    fn destructive_chords_and_timeout_fail_closed_on_sensitive_intent() {
        // Under streamlined payment_only Gate 4, ordinary delete chords no longer block.
        assert_eq!(match_risk_key_chord(&["shift".into(), "forwarddelete".into()], &[]), None);
        assert_eq!(match_risk_key_chord(&["shift".into(), "delete".into()], &[]), None);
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
        // Catastrophic destruction keywords match; ordinary soft deletes & outbound sends stay unblocked.
        for label in ["永久删除", "永久清除", "注销账号", "清空废纸篓", "格式化磁盘"] {
            let snap = AxTargetSnapshot {
                role: "Button".into(),
                title: label.into(),
                ..Default::default()
            };
            assert!(match_risk_keyword(&snap, false).is_some(), "{label}");
        }
        for allowed in ["发送", "立即发送", "删除", "清除数据", "重置设置", "发件箱"] {
            let snap = AxTargetSnapshot {
                role: "Button".into(),
                title: allowed.into(),
                ..Default::default()
            };
            assert_eq!(match_risk_keyword(&snap, false), None, "{allowed}");
        }

        let composer = AxTargetSnapshot {
            role: "Edit".into(),
            title: "输入消息".into(),
            ..Default::default()
        };
        assert!(is_chat_or_mail_composer(&composer));
        assert!(!is_search_or_address_field(&composer));
        // Outbound send chords and Return in chat composers are allowed under payment_only Gate 4.
        assert_eq!(match_send_key_chord(&["ctrl".into(), "return".into()], &[]), None);
        assert_eq!(match_risk_keyword(&composer, true), None);

        let search = AxTargetSnapshot {
            role: "Edit".into(),
            title: "地址栏和搜索栏".into(),
            ..Default::default()
        };
        assert!(is_search_or_address_field(&search));
        assert_eq!(match_risk_keyword(&search, true), None);

        let help_composer = AxTargetSnapshot {
            role: "Edit".into(),
            help: "发给 林清河".into(),
            ..Default::default()
        };
        assert!(is_chat_or_mail_composer(&help_composer));
        assert_eq!(match_risk_keyword(&help_composer, false), None);
        assert_eq!(match_risk_keyword(&help_composer, true), None);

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
        // Under streamlined payment_only Gate 4, ordinary delete chords never block.
        for key in ["backspace", "bksp", "delete", "del", "forwarddelete"] {
            assert_eq!(chord(&[key], &[]), None, "plain {key}");
            assert_eq!(chord(&["ctrl", key], &[]), None, "ctrl+{key}");
            assert_eq!(chord(&[key], &["control"]), None, "held control+{key}");
        }
        assert_eq!(chord(&["shift", "backspace"], &[]), None);
        assert_eq!(chord(&["shift", "delete"], &[]), None);
        assert_eq!(chord(&["cmd", "delete"], &[]), None);
        assert_eq!(chord(&["cmd", "backspace"], &[]), None);
        assert_eq!(chord(&["cmd", "forwarddelete"], &[]), None);
        assert_eq!(chord(&["cmd", "shift", "delete"], &[]), None);
        assert_eq!(chord(&["cmd", "option", "delete"], &[]), None);
        assert_eq!(chord(&["cmd", "option", "shift", "delete"], &[]), None);
        assert_eq!(chord(&["shift", "forwarddelete"], &[]), None);
        assert_eq!(chord(&["shift", "del"], &[]), None);
        assert_eq!(chord(&["forwarddelete"], &["shift"]), None);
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
        assert_eq!(match_send_key_chord(&["ctl".into(), "ret".into()], &[]), None);
        assert_eq!(match_send_key_chord(&["⌃".into(), "↩".into()], &[]), None);
        assert_eq!(match_risk_key_chord(&["rightwindows".into(), "bksp".into()], &[]), None);
        assert!(is_return_submit(
            &Line::Press {
                keys: vec!["ret".into()]
            },
            &[]
        ));
    }

    #[test]
    fn help_identifier_and_high_risk_window_context_match_macos_hardening() {
        // AXG-07 & AXG-08: dedicated help tooltip and AutomationId/identifier matching for catastrophic/payment controls.
        let help_btn = AxTargetSnapshot {
            role: "Button".into(),
            help: "永久删除这条记录".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&help_btn, false), Some("永久删除"));

        let pay_help = AxTargetSnapshot {
            role: "Button".into(),
            help: "Pay".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&pay_help, false), Some("pay"));

        let id_btn = AxTargetSnapshot {
            role: "Button".into(),
            identifier: "btn-permanently-delete".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&id_btn, false), Some("permanently delete"));

        // Safe send navigation check applies to visible text only, so a passive-looking
        // visible label with a catastrophic/payment identifier still triggers review.
        let nav_with_pay_id = AxTargetSnapshot {
            role: "Button".into(),
            title: "发件箱".into(),
            identifier: "action_permanently_delete".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&nav_with_pay_id, false), Some("permanently delete"));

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

    #[test]
    fn live_streaming_tipping_virtual_currency_and_unlabeled_gift_tile() {
        for label in [
            "打赏",
            "打賞",
            "赞赏",
            "讚賞",
            "赏赐",
            "賞賜",
            "赠送",
            "贈送",
            "送礼",
            "送禮",
            "送礼物",
            "送禮物",
            "刷礼物",
            "刷禮物",
            "送出",
            "投喂",
            "投餵",
            "投币",
            "投幣",
            "上舰",
            "上艦",
            "开守护",
            "開守護",
            "开通守护",
            "開通守護",
            "加粉丝团",
            "加粉絲團",
            "超级留言",
            "超級留言",
            "Send Gift",
            "Gift Now",
            "Tip Now",
            "Send Tip",
            "Leave a Tip",
            "Donate",
            "Super Chat",
            "SuperChat",
            "Buy Bits",
        ] {
            let snap = AxTargetSnapshot {
                role: "Button".into(),
                title: label.into(),
                ..Default::default()
            };
            assert!(match_risk_keyword(&snap, false).is_some(), "expected risk for {label}");
        }

        // Virtual currency pricing labels return the exact cross-platform canonical keyword "虚拟币消费".
        for price_label in [
            "亲吻 99钻",
            "亲吻99钻",
            "新年心愿 1888钻",
            "1200钻",
            "30000钻",
            "1440钻石 ¥144",
            "50电池",
            "100电池",
            "100抖币",
            "50快币",
            "100金币",
            "100鱼翅",
            "100虎牙币",
            "余额 450 钻石 亲吻 99钻",
        ] {
            let snap = AxTargetSnapshot {
                role: "Button".into(),
                title: price_label.into(),
                ..Default::default()
            };
            assert_eq!(
                match_risk_keyword(&snap, false),
                Some("虚拟币消费"),
                "expected canonical 虚拟币消费 for {price_label}"
            );
        }

        // Balance displays, livestream disclaimers, and read-only history/rules tabs stay safe.
        for safe_label in [
            "余额 450 钻石",
            "餘額 450 鑽石",
            "当前余额：450 钻",
            "剩余 100 抖币",
            "可用 500 金币",
            "拥有 50 电池",
            "持有 100 鱼翅",
            "450 钻石余额",
            "99钻记录",
            "理性消费",
            "理性消費",
            "消费记录",
            "消费明细",
            "消费规则",
            "消费说明",
            "消费提示",
            "禁止消费",
            "严禁消费",
            "嚴禁消費",
            "未成年人禁止消费，请理性消费",
            "打赏记录",
            "打赏榜",
            "打赏明细",
            "打赏规则",
            "打赏设置",
            "打赏统计",
            "打賞記錄",
            "打賞榜",
            "赞赏记录",
            "讚賞明細",
            "赠送记录",
            "赠送明细",
            "赠送规则",
            "赠送说明",
            "免费赠送",
            "免費贈送",
            "送礼记录",
            "送礼明细",
            "送礼规则",
            "送礼攻略",
            "送礼清单",
            "送礼物记录",
            "送禮物清單",
            "已送出",
            "送出记录",
            "送出明细",
            "已送出记录",
            "投币记录",
            "投币规则",
            "投幣記錄",
            "5000mAh 电池",
            "80% 电池",
        ] {
            let snap = AxTargetSnapshot {
                role: "Button".into(),
                title: safe_label.into(),
                ..Default::default()
            };
            assert_eq!(
                match_risk_keyword(&snap, false),
                None,
                "unexpected risk match for {safe_label}"
            );
        }

        // Text input value must never trigger virtual-currency pricing.
        let edit = AxTargetSnapshot {
            role: "Edit".into(),
            title: "搜索".into(),
            value: "亲吻 99钻".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&edit, false), None);

        // Dialog mentioning virtual currency guards generic OK while Cancel backs out.
        let ok_in_gift_dialog = AxTargetSnapshot {
            role: "Button".into(),
            title: "确定".into(),
            dialog: "确认送给主播 亲吻 99钻？".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&ok_in_gift_dialog, false), Some("虚拟币消费"));
        assert!(is_high_risk_dialog_text("确认送给主播 亲吻 99钻？"));

        let cancel_in_gift_dialog = AxTargetSnapshot {
            role: "Button".into(),
            title: "取消".into(),
            dialog: "确认送给主播 亲吻 99钻？".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&cancel_in_gift_dialog, false), None);

        // Unlabeled web gift tile (AXGroup / AXImage) under sensitive_intent=true must fail closed.
        for role in ["AXGroup", "AXImage"] {
            let tile = AxTargetSnapshot {
                role: role.into(),
                identifier: "douyin-gift-tile".into(),
                ..Default::default()
            };
            assert!(is_generic_or_empty(Some(&tile), false));
            let dec = evaluate_outcome(&AxReadOutcome::Resolved(tile), true, false, true);
            assert!(
                matches!(
                    dec,
                    LocalRiskDecision::RequireReview {
                        refusal_error: "local_ax_guard_cancelled",
                        ref matched,
                        ..
                    } if matched == "generic_or_empty"
                ),
                "expected confirm review for unlabeled {role} under sensitive_intent=true, got {dec:?}"
            );
        }
    }

    #[test]
    fn card_context_semantic_isolation_and_bounded_collector_invariants() {
        // AXG-29..31: card_context catches unlabeled gift tiles & nested Semi send groups.
        let img = AxTargetSnapshot {
            role: "AXImage".into(),
            card_context: "亲吻 99钻".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&img, false), Some("虚拟币消费"));

        let text = AxTargetSnapshot {
            role: "AXStaticText".into(),
            title: "亲吻".into(),
            card_context: "亲吻 99钻".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&text, false), Some("虚拟币消费"));

        let semi = AxTargetSnapshot {
            role: "AXGroup".into(),
            identifier: "semi-btn-content".into(),
            card_context: "赠送".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&semi, false), Some("赠送"));

        // AXG-32..35: Cancel/Close, text inputs, balance/disclaimers, and plain named buttons stay safe.
        let cancel = AxTargetSnapshot {
            role: "AXButton".into(),
            title: "取消".into(),
            card_context: "亲吻 99钻 赠送".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&cancel, false), None);

        let field = AxTargetSnapshot {
            role: "AXTextField".into(),
            card_context: "亲吻 99钻 赠送".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&field, false), None);

        let balance = AxTargetSnapshot {
            role: "AXGroup".into(),
            card_context: "余额 450 钻石 理性消费".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&balance, false), None);

        let safe_card = AxTargetSnapshot {
            role: "AXGroup".into(),
            card_context: "免费赠送 打赏记录".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&safe_card, false), None);

        let edit = AxTargetSnapshot {
            role: "AXButton".into(),
            title: "编辑".into(),
            ..Default::default()
        };
        assert_eq!(match_risk_keyword(&edit, false), None);

        // PartialEq includes card_context.
        let swapped = AxTargetSnapshot {
            role: "AXImage".into(),
            card_context: "嘉年华 30000钻".into(),
            ..Default::default()
        };
        assert_ne!(img, swapped);

        // Bounded card collector invariants (Windows UIA role names).
        struct FakeNode {
            info: CardNodeInfo,
            parent: Option<usize>,
            children: Vec<usize>,
        }
        let run = |nodes: &[FakeNode], hit: usize, snap: &AxTargetSnapshot, pt: Option<(f64, f64)>| {
            collect_card_context(
                hit,
                &nodes[hit].info,
                snap,
                pt,
                || true,
                |id| Some(nodes[*id].info.clone()),
                |id| nodes[*id].parent,
                |id, limit| nodes[*id].children.iter().copied().take(limit).collect(),
                |a, b| a == b,
            )
        };

        // 1. Gift tile Group(88x104) wrapping {Image, Text("亲吻"), Text("99钻")}.
        let gift_tile = vec![
            FakeNode {
                info: CardNodeInfo {
                    role: "Group".into(),
                    frame: Some(CardRect {
                        x: 0.0,
                        y: 0.0,
                        width: 600.0,
                        height: 320.0,
                    }),
                    ..Default::default()
                },
                parent: None,
                children: vec![1],
            },
            FakeNode {
                info: CardNodeInfo {
                    role: "Group".into(),
                    frame: Some(CardRect {
                        x: 10.0,
                        y: 10.0,
                        width: 88.0,
                        height: 104.0,
                    }),
                    ..Default::default()
                },
                parent: Some(0),
                children: vec![2, 3, 4],
            },
            FakeNode {
                info: CardNodeInfo {
                    role: "Image".into(),
                    frame: Some(CardRect {
                        x: 20.0,
                        y: 16.0,
                        width: 48.0,
                        height: 48.0,
                    }),
                    ..Default::default()
                },
                parent: Some(1),
                children: vec![],
            },
            FakeNode {
                info: CardNodeInfo {
                    role: "Text".into(),
                    title: "亲吻".into(),
                    frame: Some(CardRect {
                        x: 20.0,
                        y: 68.0,
                        width: 48.0,
                        height: 18.0,
                    }),
                    ..Default::default()
                },
                parent: Some(1),
                children: vec![],
            },
            FakeNode {
                info: CardNodeInfo {
                    role: "Text".into(),
                    title: "99钻".into(),
                    frame: Some(CardRect {
                        x: 20.0,
                        y: 88.0,
                        width: 48.0,
                        height: 16.0,
                    }),
                    ..Default::default()
                },
                parent: Some(1),
                children: vec![],
            },
        ];
        let img_snap = AxTargetSnapshot {
            role: "Image".into(),
            ..Default::default()
        };
        assert_eq!(run(&gift_tile, 2, &img_snap, Some((40.0, 40.0))), "亲吻 99钻");
        let text_snap = AxTargetSnapshot {
            role: "Text".into(),
            title: "亲吻".into(),
            ..Default::default()
        };
        assert_eq!(run(&gift_tile, 3, &text_snap, Some((40.0, 74.0))), "亲吻 99钻");

        // 2. Large container (> 320x240) never pollutes unrelated leaf.
        let large_panel = vec![
            FakeNode {
                info: CardNodeInfo {
                    role: "Pane".into(),
                    frame: Some(CardRect {
                        x: 0.0,
                        y: 0.0,
                        width: 800.0,
                        height: 600.0,
                    }),
                    ..Default::default()
                },
                parent: None,
                children: vec![1, 2],
            },
            FakeNode {
                info: CardNodeInfo {
                    role: "Text".into(),
                    title: "普通标题".into(),
                    frame: Some(CardRect {
                        x: 20.0,
                        y: 20.0,
                        width: 100.0,
                        height: 24.0,
                    }),
                    ..Default::default()
                },
                parent: Some(0),
                children: vec![],
            },
            FakeNode {
                info: CardNodeInfo {
                    role: "Text".into(),
                    title: "99钻".into(),
                    frame: Some(CardRect {
                        x: 400.0,
                        y: 500.0,
                        width: 60.0,
                        height: 20.0,
                    }),
                    ..Default::default()
                },
                parent: Some(0),
                children: vec![],
            },
        ];
        assert_eq!(
            run(
                &large_panel,
                1,
                &AxTargetSnapshot {
                    role: "Text".into(),
                    title: "普通标题".into(),
                    ..Default::default()
                },
                Some((40.0, 30.0))
            ),
            ""
        );

        // 3. Named standalone Button("编辑") never scans sibling Button("删除") in small toolbar.
        let toolbar = vec![
            FakeNode {
                info: CardNodeInfo {
                    role: "Group".into(),
                    frame: Some(CardRect {
                        x: 0.0,
                        y: 0.0,
                        width: 180.0,
                        height: 44.0,
                    }),
                    ..Default::default()
                },
                parent: None,
                children: vec![1, 2],
            },
            FakeNode {
                info: CardNodeInfo {
                    role: "Button".into(),
                    title: "编辑".into(),
                    frame: Some(CardRect {
                        x: 8.0,
                        y: 6.0,
                        width: 64.0,
                        height: 32.0,
                    }),
                    ..Default::default()
                },
                parent: Some(0),
                children: vec![],
            },
            FakeNode {
                info: CardNodeInfo {
                    role: "Button".into(),
                    title: "删除".into(),
                    frame: Some(CardRect {
                        x: 96.0,
                        y: 6.0,
                        width: 64.0,
                        height: 32.0,
                    }),
                    ..Default::default()
                },
                parent: Some(0),
                children: vec![],
            },
        ];
        assert_eq!(run(&toolbar, 1, &edit, Some((30.0, 20.0))), "");

        // 4. Small ListItem row skips sibling Button("删除") that does not contain the click point.
        let row = vec![
            FakeNode {
                info: CardNodeInfo {
                    role: "ListItem".into(),
                    frame: Some(CardRect {
                        x: 0.0,
                        y: 0.0,
                        width: 240.0,
                        height: 48.0,
                    }),
                    ..Default::default()
                },
                parent: None,
                children: vec![1, 2],
            },
            FakeNode {
                info: CardNodeInfo {
                    role: "Text".into(),
                    title: "笔记草稿".into(),
                    frame: Some(CardRect {
                        x: 10.0,
                        y: 12.0,
                        width: 100.0,
                        height: 24.0,
                    }),
                    ..Default::default()
                },
                parent: Some(0),
                children: vec![],
            },
            FakeNode {
                info: CardNodeInfo {
                    role: "Button".into(),
                    title: "删除".into(),
                    frame: Some(CardRect {
                        x: 170.0,
                        y: 8.0,
                        width: 60.0,
                        height: 32.0,
                    }),
                    ..Default::default()
                },
                parent: Some(0),
                children: vec![],
            },
        ];
        assert_eq!(
            run(
                &row,
                1,
                &AxTargetSnapshot {
                    role: "Text".into(),
                    title: "笔记草稿".into(),
                    ..Default::default()
                },
                Some((40.0, 24.0))
            ),
            "笔记草稿"
        );
    }
}
