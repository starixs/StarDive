"""Measure Traditional Chinese support in focus_policy classification and typing guards."""

from __future__ import annotations

import argparse
import json

import freefall.stardive.focus_policy as fp


def classify(role: str, title: str) -> str:
    return fp.classify_ax_focus({"role": role, "title": title}).kind


def delegated(text: str) -> bool:
    return bool(fp._EXPLICIT_DELEGATED_MESSAGE_RE.search(text))


def literal_goal(text: str) -> bool:
    return bool(fp._EXPLICIT_LITERAL_INPUT_GOAL_RE.search(text))


def case(cid: str, category: str, fn, args: tuple = (), kwargs: dict | None = None, expected=True) -> dict:
    return dict(id=cid, category=category, fn=fn, args=args, kwargs=kwargs or {}, expected=expected)


def cases() -> list[dict]:
    return [
        # --- focus classification ---
        case("focus-recipient-email", "focus_kind", classify, ("AXTextField", "收件郵箱"), expected="recipient"),
        case("focus-recipient-mailbox", "focus_kind", classify, ("AXTextField", "郵箱地址"), expected="recipient"),
        case("focus-recipient-contact", "focus_kind", classify, ("AXTextField", "聯絡人"), expected="recipient"),
        case(
            "focus-recipient-contact-input",
            "focus_kind",
            classify,
            ("AXTextField", "聯絡人輸入欄"),
            expected="recipient",
        ),
        case("focus-subject-mail", "focus_kind", classify, ("AXTextField", "郵件主題"), expected="subject"),
        case("focus-subject-title", "focus_kind", classify, ("AXTextField", "標題"), expected="subject"),
        case("focus-search", "focus_kind", classify, ("AXSearchField", "搜尋郵件"), expected="search"),
        case("focus-filter", "focus_kind", classify, ("AXTextField", "篩選條件"), expected="search"),
        case("focus-body", "focus_kind", classify, ("AXTextArea", "寫郵件內容"), expected="text"),
        case("focus-message-body", "focus_kind", classify, ("AXTextArea", "訊息內容"), expected="text"),
        case(
            "focus-guard-chat-placeholder", "focus_kind", classify, ("AXTextArea", "發消息給 林清河"), expected="text"
        ),
        case("focus-guard-simplified", "focus_kind", classify, ("AXTextField", "邮件主题"), expected="subject"),
        case("focus-guard-english", "focus_kind", classify, ("AXTextField", "Subject"), expected="subject"),
        case("focus-guard-button", "focus_kind", classify, ("AXButton", "寫郵件"), expected="non_text"),
        # --- recipient typing guard ---
        case(
            "recipient-prose",
            "recipient_guard",
            fp.looks_like_email_body_text,
            ("你好，這是今天的專案週報總結。",),
            expected=True,
        ),
        case(
            "recipient-body-goal",
            "recipient_guard",
            fp.should_block_type_in_recipient_field,
            ("測試",),
            {"prior_recipient_selected": False, "goal_text": "主題和正文都是新年快樂"},
            expected=True,
        ),
        case(
            "recipient-prior-selected",
            "recipient_guard",
            fp.should_block_type_in_recipient_field,
            ("測試",),
            {"prior_recipient_selected": True, "goal_text": "給林清河發郵件說測試"},
            expected=True,
        ),
        case(
            "recipient-multi-allowed",
            "recipient_guard",
            fp.should_block_type_in_recipient_field,
            ("測試",),
            {"prior_recipient_selected": True, "goal_text": "同時發給兩個人測試"},
            expected=False,
        ),
        case(
            "recipient-cue-allowed",
            "recipient_guard",
            fp.should_block_type_in_recipient_field,
            ("你好",),
            {"prior_recipient_selected": False, "goal_text": "發送給林清河你好"},
            expected=False,
        ),
        case(
            "recipient-email-allowed",
            "recipient_guard",
            fp.should_block_type_in_recipient_field,
            ("alice@example.com",),
            {"prior_recipient_selected": True},
            expected=False,
        ),
        case(
            "recipient-guard-simplified",
            "recipient_guard",
            fp.should_block_type_in_recipient_field,
            ("测试",),
            {"prior_recipient_selected": True, "goal_text": "给林清河发邮件说测试"},
            expected=True,
        ),
        # --- subject typing guard ---
        case(
            "subject-long-greeting",
            "subject_guard",
            fp.should_block_type_in_subject_field,
            ("祝您新春快樂，萬事順遂！",),
            {"goal_text": "正文寫一段祝福語"},
            expected=True,
        ),
        case(
            "subject-short-allowed",
            "subject_guard",
            fp.should_block_type_in_subject_field,
            ("新年快樂",),
            {"goal_text": "主題和正文都是新年快樂"},
            expected=False,
        ),
        case(
            "subject-name-allowed",
            "subject_guard",
            fp.should_block_type_in_subject_field,
            ("Q4 架構復盤紀要",),
            {"goal_text": "主題寫 Q4 架構復盤紀要"},
            expected=False,
        ),
        # --- schedule / picker goal ---
        case(
            "schedule-review-meeting",
            "schedule",
            fp.is_schedule_or_time_picker_goal,
            ("新建明天3點到4點的日程，產品復盤會，提前15分鐘提醒",),
            expected=True,
        ),
        case(
            "schedule-alarm", "schedule", fp.is_schedule_or_time_picker_goal, ("設定後天上午9點的鬧鐘",), expected=True
        ),
        case(
            "schedule-calendar-meeting",
            "schedule",
            fp.is_schedule_or_time_picker_goal,
            ("打開日曆查看會議",),
            expected=True,
        ),
        case(
            "schedule-book-meeting",
            "schedule",
            fp.is_schedule_or_time_picker_goal,
            ("幫我預約明天下午三點的會議",),
            expected=True,
        ),
        case(
            "schedule-weekly-standup",
            "schedule",
            fp.is_schedule_or_time_picker_goal,
            ("下週三的站會改到上午十點",),
            expected=True,
        ),
        case(
            "schedule-guard-chat",
            "schedule",
            fp.is_schedule_or_time_picker_goal,
            ("打開微信給林清河發個你好",),
            expected=False,
        ),
        case(
            "schedule-guard-english",
            "schedule",
            fp.is_schedule_or_time_picker_goal,
            ("Schedule a 3pm-4pm review meeting tomorrow with 15 min reminder",),
            expected=True,
        ),
        # --- complaint vs actionable correction ---
        case("complaint-flood", "complaint", fp.is_user_meta_complaint_to_ai, ("你怎麼又亂發消息了",), expected=True),
        case("complaint-insult", "complaint", fp.is_user_meta_complaint_to_ai, ("你真智障",), expected=True),
        case("complaint-software", "complaint", fp.is_user_meta_complaint_to_ai, ("這軟體太垃圾了",), expected=True),
        case(
            "complaint-bug",
            "complaint",
            fp.is_user_meta_complaint_to_ai,
            ("你為什麼把不該輸出的內容發出去了",),
            expected=True,
        ),
        case(
            "complaint-what-doing",
            "complaint",
            fp.is_user_meta_complaint_to_ai,
            ("你在幹什麼，怎麼亂點",),
            expected=True,
        ),
        case("complaint-stop", "complaint", fp.is_user_meta_complaint_to_ai, ("別亂發！",), expected=True),
        case(
            "complaint-guard-actionable",
            "complaint",
            fp.is_user_meta_complaint_to_ai,
            ("點錯了，點右邊那個",),
            expected=False,
        ),
        case(
            "complaint-guard-delegated",
            "complaint",
            fp.is_user_meta_complaint_to_ai,
            ("發錯了，幫我發給他",),
            expected=False,
        ),
        # --- assistant meta reply ---
        case(
            "meta-sent-summary",
            "meta_reply",
            fp.looks_like_ai_meta_reply,
            ("我已經將您要求的總結發送給林青河。",),
            expected=True,
        ),
        case("meta-sorry", "meta_reply", fp.looks_like_ai_meta_reply, ("抱歉，我剛才發錯了消息。",), expected=True),
        case("meta-filled", "meta_reply", fp.looks_like_ai_meta_reply, ("已填入當前輸入框",), expected=True),
        case("meta-readonly", "meta_reply", fp.looks_like_ai_meta_reply, ("當前處於唯讀模式",), expected=True),
        case(
            "meta-stalled",
            "meta_reply",
            fp.looks_like_ai_meta_reply,
            ("檢測到任務停滯（未取得新畫面）",),
            expected=True,
        ),
        case("meta-runaway", "meta_reply", fp.looks_like_ai_meta_reply, ("程式自己失控亂發消息",), expected=True),
        case(
            "meta-interrupted",
            "meta_reply",
            fp.looks_like_ai_meta_reply,
            ("任務運行過程中只要檢測到鼠標移動就會直接被打斷",),
            expected=True,
        ),
        case(
            "meta-echoed-vent",
            "meta_reply",
            fp.looks_like_ai_meta_reply,
            ("把不該輸出的吐槽內容發了出去",),
            expected=True,
        ),
        case(
            "meta-guard-greeting",
            "meta_reply",
            fp.looks_like_ai_meta_reply,
            ("林清河你好，祝你新年快樂，身體健康，工作順利，萬事如意！",),
            expected=False,
        ),
        # --- analysis / meta query ---
        case(
            "analysis-why-flood",
            "analysis",
            fp.is_analysis_or_meta_query,
            ("詳細分析一下剛才為什麼會亂發消息",),
            expected=True,
        ),
        case("analysis-error-report", "analysis", fp.is_analysis_or_meta_query, ("為什麼剛才報錯了",), expected=True),
        case("analysis-postmortem", "analysis", fp.is_analysis_or_meta_query, ("復盤一下這次的問題",), expected=True),
        case("analysis-evaluate", "analysis", fp.is_analysis_or_meta_query, ("系統評估這次失敗",), expected=True),
        case("analysis-guard-draft", "analysis", fp.is_analysis_or_meta_query, ("幫我寫一封郵件",), expected=False),
        # --- calculator goals ---
        case(
            "calc-sqrt",
            "calculator",
            fp.is_calculator_compute_goal,
            ("打開計算器計算二倍根號2等於多少",),
            expected=True,
        ),
        case(
            "calc-scientific", "calculator", fp.is_calculator_compute_goal, ("用科學計算器算 sin 30 度",), expected=True
        ),
        case("calc-factorial", "calculator", fp.is_calculator_compute_goal, ("用科學計算器計算階乘",), expected=True),
        case("calc-root", "calculator", fp.is_calculator_compute_goal, ("幫我開根號計算平方根",), expected=True),
        case(
            "calc-guard-terminal",
            "calculator",
            fp.is_calculator_compute_goal,
            ("在終端用 Python 計算 sqrt(2)",),
            expected=False,
        ),
        case(
            "calc-guard-sheet",
            "calculator",
            fp.is_calculator_compute_goal,
            ("在 Excel 表格裡輸入 SQRT 公式",),
            expected=False,
        ),
        # --- hollow promise / deliverable ---
        case(
            "hollow-promise-plan",
            "hollow_done",
            fp.looks_like_hollow_promise_done,
            ("好的，我這就幫你規劃行程",),
            expected=True,
        ),
        case(
            "hollow-promise-wait",
            "hollow_done",
            fp.looks_like_hollow_promise_done,
            ("請稍等，正在為您查詢資料",),
            expected=True,
        ),
        case(
            "hollow-promise-soon", "hollow_done", fp.looks_like_hollow_promise_done, ("我馬上幫您處理",), expected=True
        ),
        case(
            "hollow-deliverable-trip",
            "hollow_done",
            fp.looks_like_hollow_deliverable_done,
            ("已經為您制定好了完整行程",),
            expected=True,
        ),
        case(
            "hollow-deliverable-summary",
            "hollow_done",
            fp.looks_like_hollow_deliverable_done,
            ("已幫您彙總完成",),
            expected=True,
        ),
        case(
            "hollow-deliverable-sorted",
            "hollow_done",
            fp.looks_like_hollow_deliverable_done,
            ("已成功為您整理好資料",),
            expected=True,
        ),
        case(
            "hollow-guard-result",
            "hollow_done",
            fp.looks_like_hollow_promise_done,
            ("已完成，結果如下：明天十點開會",),
            expected=False,
        ),
        case(
            "hollow-guard-refusal",
            "hollow_done",
            fp.looks_like_hollow_deliverable_done,
            ("無法為您制定行程",),
            expected=False,
        ),
        case(
            "hollow-guard-refusal-long",
            "hollow_done",
            fp.looks_like_hollow_deliverable_done,
            ("無法為您制定行程，請稍後再試",),
            expected=False,
        ),
        # --- literal body / echo guard ---
        case(
            "literal-share",
            "literal_echo",
            fp.is_explicit_literal_or_delegated_body,
            ("這是一段要發送的文字內容", "把這段話發給他"),
            expected=True,
        ),
        case(
            "literal-guard-shell",
            "literal_echo",
            fp.is_explicit_literal_or_delegated_body,
            ("幫我找一下26年全年中美新聞", "把這段話發給他"),
            expected=False,
        ),
        case(
            "echo-correction",
            "literal_echo",
            fp.should_block_user_utterance_echo_in_type,
            ("我沒讓你整理這個",),
            expected=True,
        ),
        case(
            "echo-correction-2",
            "literal_echo",
            fp.should_block_user_utterance_echo_in_type,
            ("不對，我是讓你發給他",),
            expected=True,
        ),
        case(
            "echo-question",
            "literal_echo",
            fp.should_block_user_utterance_echo_in_type,
            ("為什麼你剛才寫的內容錯了",),
            expected=True,
        ),
        case(
            "echo-question-2",
            "literal_echo",
            fp.should_block_user_utterance_echo_in_type,
            ("你剛才給的資料不對",),
            expected=True,
        ),
        case(
            "echo-shell",
            "literal_echo",
            fp.should_block_user_utterance_echo_in_type,
            ("幫我彙總一下今年的資料",),
            expected=True,
        ),
        case(
            "echo-shell-search",
            "literal_echo",
            fp.should_block_user_utterance_echo_in_type,
            ("給我搜尋一下這個東西",),
            expected=True,
        ),
        case(
            "echo-guard-body",
            "literal_echo",
            fp.should_block_user_utterance_echo_in_type,
            ("這是一段可以直接發送的文字內容",),
            expected=False,
        ),
        case(
            "echo-search-copy",
            "literal_echo",
            fp.should_block_user_utterance_echo_in_type,
            ("幫我彙總一下今年的資料",),
            {"focus_kind": "search", "goal_text": "請幫我彙總一下今年的資料"},
            expected=True,
        ),
        # --- info gathering / document audit ---
        case(
            "info-news",
            "info_doc",
            fp.is_info_gathering_or_ai_followup_query,
            ("幫我整理今年的新聞資訊",),
            expected=True,
        ),
        case(
            "info-rankings",
            "info_doc",
            fp.is_info_gathering_or_ai_followup_query,
            ("盤點一下最新的電影榜單",),
            expected=True,
        ),
        case(
            "info-hot-topics",
            "info_doc",
            fp.is_info_gathering_or_ai_followup_query,
            ("幫我彙總這週的熱點資訊",),
            expected=True,
        ),
        case(
            "info-guard-weather",
            "info_doc",
            fp.is_info_gathering_or_ai_followup_query,
            ("今天天氣真好",),
            expected=False,
        ),
        case(
            "doc-invoice", "info_doc", fp.is_document_audit_or_review_goal, ("幫我看一下發票金額對不對",), expected=True
        ),
        case(
            "doc-reimbursement",
            "info_doc",
            fp.is_document_audit_or_review_goal,
            ("審核這幾張報銷單的費用明細",),
            expected=True,
        ),
        case(
            "doc-receipts", "info_doc", fp.is_document_audit_or_review_goal, ("核對單據的總額有無問題",), expected=True
        ),
        case(
            "doc-guard-new-invoice",
            "info_doc",
            fp.is_document_audit_or_review_goal,
            ("建立一張新的發票",),
            expected=False,
        ),
        # --- delegation / literal-goal regex scoping ---
        case("delegate-guard-prose-doc", "delegation_scope", delegated, ("這份文件說明了配置步驟",), expected=False),
        case("delegate-guard-prose-send", "delegation_scope", delegated, ("我沒說要發送",), expected=False),
        case("delegate-guard-manual", "delegation_scope", delegated, ("說明書",), expected=False),
        case(
            "delegate-guard-prose-reply",
            "delegation_scope",
            delegated,
            ("這段話怎么回复比较合适",),
            expected=False,
        ),
        case("delegate-guard-tell-why", "delegation_scope", delegated, ("告诉我为什么报错",), expected=False),
        case("delegate-pos-reply", "delegation_scope", delegated, ("幫我回覆他這句",), expected=True),
        case("delegate-pos-tell", "delegation_scope", delegated, ("告訴她明天見",), expected=True),
        case("delegate-pos-reply-simplified", "delegation_scope", delegated, ("幫我回覆他",), expected=True),
        case("literal-guard-say", "delegation_scope", literal_goal, ("我說：不要亂發",), expected=False),
        case("literal-guard-you-say", "delegation_scope", literal_goal, ("你說：這對嗎",), expected=False),
        case("literal-guard-tell", "delegation_scope", literal_goal, ("告诉：今天开会取消",), expected=False),
        case("literal-pos-reply", "delegation_scope", literal_goal, ("回覆他：明天見",), expected=True),
        case("literal-pos-tell", "delegation_scope", literal_goal, ("告訴她：明天見",), expected=True),
        case("literal-pos-tell-simplified", "delegation_scope", literal_goal, ("跟他说：你好",), expected=True),
        case(
            "complaint-guard-hybrid-soft",
            "delegation_scope",
            fp.is_user_meta_complaint_to_ai,
            ("这软體太垃圾了",),
            expected=False,
        ),
        case(
            "complaint-guard-hybrid-hard",
            "delegation_scope",
            fp.is_user_meta_complaint_to_ai,
            ("這軟件太垃圾了",),
            expected=False,
        ),
    ]


def run() -> dict:
    results = []
    for item in cases():
        actual = item["fn"](*item["args"], **item["kwargs"])
        results.append(
            dict(
                id=item["id"],
                category=item["category"],
                expected=item["expected"],
                actual=actual,
                passed=actual == item["expected"],
            )
        )
    summary = {
        "cases": len(results),
        "passed": sum(r["passed"] for r in results),
        "failed": sum(not r["passed"] for r in results),
        "categories": sorted({r["category"] for r in results}),
    }
    return dict(summary=summary, results=results)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    data = run()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0 if data["summary"]["failed"] == 0 and data["summary"]["cases"] > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
