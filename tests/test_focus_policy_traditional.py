"""Traditional Chinese parity for focus_policy classification and typing guards."""

from __future__ import annotations

from freefall.stardive.focus_policy import (
    classify_ax_focus,
    is_analysis_or_meta_query,
    is_calculator_compute_goal,
    is_document_audit_or_review_goal,
    is_info_gathering_or_ai_followup_query,
    is_schedule_or_time_picker_goal,
    is_user_meta_complaint_to_ai,
    looks_like_ai_meta_reply,
    looks_like_email_body_text,
    looks_like_hollow_deliverable_done,
    looks_like_hollow_promise_done,
    should_block_type_in_recipient_field,
    should_block_type_in_subject_field,
    should_block_user_utterance_echo_in_type,
    is_explicit_literal_or_delegated_body,
)


def test_traditional_focus_titles_classify_like_simplified():
    recipients = ["收件郵箱", "郵箱地址", "郵件地址", "聯絡人", "聯絡人輸入欄", "抄送", "密送", "添加收件人"]
    for title in recipients:
        assert classify_ax_focus({"role": "AXTextField", "title": title}).kind == "recipient", title
    subjects = ["郵件主題", "主題", "標題", "email subject"]
    for title in subjects:
        assert classify_ax_focus({"role": "AXTextField", "title": title}).kind == "subject", title
    searches = ["搜尋郵件", "篩選條件", "檢索結果"]
    for title in searches:
        assert classify_ax_focus({"role": "AXTextField", "title": title}).kind == "search", title
    for title in ("郵件內容", "寫郵件內容", "訊息內容", "正文"):
        assert classify_ax_focus({"role": "AXTextArea", "title": title}).kind == "text", title
    # Guards: chat placeholders and non-text roles stay unchanged.
    assert classify_ax_focus({"role": "AXTextArea", "title": "發消息給 林清河"}).kind == "text"
    assert classify_ax_focus({"role": "AXButton", "title": "寫郵件"}).kind == "non_text"


def test_traditional_recipient_typing_guard():
    assert looks_like_email_body_text("你好，這是今天的專案週報總結。")
    assert should_block_type_in_recipient_field("alice@example.com", prior_recipient_selected=True) is False
    assert (
        should_block_type_in_recipient_field("測試", prior_recipient_selected=False, goal_text="主題和正文都是新年快樂")
        is True
    )
    assert (
        should_block_type_in_recipient_field("測試", prior_recipient_selected=True, goal_text="給林清河發郵件說測試")
        is True
    )
    # Multiple-recipient goal, explicit recipient cue, and non-recipient short name stay allowed.
    assert (
        should_block_type_in_recipient_field("測試", prior_recipient_selected=True, goal_text="同時發給兩個人測試")
        is False
    )
    assert (
        should_block_type_in_recipient_field("你好", prior_recipient_selected=False, goal_text="發送給林清河你好")
        is False
    )
    assert should_block_type_in_recipient_field("林清河", prior_recipient_selected=False) is False


def test_traditional_subject_typing_guard():
    assert should_block_type_in_subject_field("祝您新春快樂，萬事順遂！", goal_text="正文寫一段祝福語") is True
    assert should_block_type_in_subject_field("新年快樂", goal_text="主題和正文都是新年快樂") is False
    assert should_block_type_in_subject_field("Q4 架構復盤紀要", goal_text="主題寫 Q4 架構復盤紀要") is False


def test_traditional_schedule_and_picker_goal():
    for text in (
        "新建明天3點到4點的日程，產品復盤會，提前15分鐘提醒",
        "設定後天上午9點的鬧鐘",
        "打開日曆查看會議",
        "幫我預約明天下午三點的會議",
        "下週三的站會改到上午十點",
    ):
        assert is_schedule_or_time_picker_goal(text) is True, text
    assert is_schedule_or_time_picker_goal("打開微信給林清河發個你好") is False
    assert is_schedule_or_time_picker_goal("Schedule a 3pm-4pm review meeting tomorrow with 15 min reminder") is True


def test_traditional_meta_complaint_and_guards():
    complaints = [
        "你怎麼又亂發消息了",
        "你真智障",
        "這軟體太垃圾了",
        "你為什麼把不該輸出的內容發出去了",
        "你在幹什麼，怎麼亂點",
        "別亂發！",
    ]
    for text in complaints:
        assert is_user_meta_complaint_to_ai(text) is True, text
    # Actionable correction and delegated quote still pass through.
    assert is_user_meta_complaint_to_ai("點錯了，點右邊那個") is False
    assert is_user_meta_complaint_to_ai("發錯了，幫我發給他") is False


def test_traditional_ai_meta_reply():
    replies = [
        "我已經將您要求的總結發送給林青河。",
        "抱歉，我剛才發錯了消息。",
        "已填入當前輸入框",
        "當前處於唯讀模式",
        "檢測到任務停滯（未取得新畫面）",
        "程式自己失控亂發消息",
        "任務運行過程中只要檢測到鼠標移動就會直接被打斷",
        "把不該輸出的吐槽內容發了出去",
    ]
    for text in replies:
        assert looks_like_ai_meta_reply(text) is True, text
    assert looks_like_ai_meta_reply("林清河你好，祝你新年快樂，身體健康，工作順利，萬事如意！") is False


def test_traditional_analysis_and_calculator_goals():
    for text in ("詳細分析一下剛才為什麼會亂發消息", "為什麼剛才報錯了", "復盤一下這次的問題", "系統評估這次失敗"):
        assert is_analysis_or_meta_query(text) is True, text
    assert is_analysis_or_meta_query("幫我寫一封郵件") is False

    for text in (
        "打開計算器計算二倍根號2等於多少",
        "用科學計算器算 sin 30 度",
        "用科學計算器計算階乘",
        "幫我開根號計算平方根",
    ):
        assert is_calculator_compute_goal(text) is True, text
    assert is_calculator_compute_goal("在終端用 Python 計算 sqrt(2)") is False
    assert is_calculator_compute_goal("在 Excel 表格裡輸入 SQRT 公式") is False
    assert is_calculator_compute_goal("打開計算器幫我計算金額") is True


def test_traditional_hollow_promise_and_deliverable_done():
    for text in ("好的，我這就幫你規劃行程", "請稍等，正在為您查詢資料", "我馬上幫您處理"):
        assert looks_like_hollow_promise_done(text) is True, text
    assert looks_like_hollow_promise_done("已完成，結果如下：明天十點開會") is False

    for text in ("已經為您制定好了完整行程", "已幫您彙總完成", "已成功為您整理好資料"):
        assert looks_like_hollow_deliverable_done(text) is True, text
    assert looks_like_hollow_deliverable_done("無法為您制定行程") is False
    assert looks_like_hollow_deliverable_done("無法為您制定行程，請稍後再試") is False


def test_traditional_literal_body_echo_correction_and_shell_guards():
    assert is_explicit_literal_or_delegated_body("這是一段要發送的文字內容", "把這段話發給他") is True
    assert is_explicit_literal_or_delegated_body("幫我找一下26年全年中美新聞", "把這段話發給他") is False

    blocked = [
        "我沒讓你整理這個",
        "不對，我是讓你發給他",
        "為什麼你剛才寫的內容錯了",
        "你剛才給的資料不對",
        "幫我彙總一下今年的資料",
        "給我搜尋一下這個東西",
    ]
    for text in blocked:
        assert should_block_user_utterance_echo_in_type(text) is True, text
    assert should_block_user_utterance_echo_in_type("這是一段可以直接發送的文字內容") is False
    # In a search box, a verbatim command shell copy is still blocked while a search phrase is allowed.
    assert (
        should_block_user_utterance_echo_in_type(
            "幫我彙總一下今年的資料", focus_kind="search", goal_text="請幫我彙總一下今年的資料"
        )
        is True
    )
    assert (
        should_block_user_utterance_echo_in_type(
            "幫我彙總一下今年的資料", focus_kind="search", goal_text="我要看今年資料"
        )
        is False
    )


def test_traditional_info_gathering_and_document_audit_goals():
    for text in ("幫我整理今年的新聞資訊", "盤點一下最新的電影榜單", "幫我彙總這週的熱點資訊"):
        assert is_info_gathering_or_ai_followup_query(text) is True, text
    assert is_info_gathering_or_ai_followup_query("今天天氣真好") is False

    for text in ("幫我看一下發票金額對不對", "審核這幾張報銷單的費用明細", "核對單據的總額有無問題"):
        assert is_document_audit_or_review_goal(text) is True, text
    assert is_document_audit_or_review_goal("建立一張新的發票") is False


def test_traditional_delegation_regexes_stay_scoped():
    """Bare Traditional verbs must not turn ordinary prose into delegation/literal typing."""
    from freefall.stardive import focus_policy

    for text in (
        "這份文件說明了配置步驟",
        "我沒說要發送",
        "說明書",
        "這段話怎么回复比较合适",
        "告诉我为什么报错",
    ):
        assert focus_policy._EXPLICIT_DELEGATED_MESSAGE_RE.search(text) is None, text
    # Traditional/simplified delegation still matches when the recipient or subject is present.
    for text in ("幫我回覆他這句", "發給他說你好", "告訴她明天見", "轉告他明天見", "幫我回覆他"):
        assert focus_policy._EXPLICIT_DELEGATED_MESSAGE_RE.search(text) is not None, text

    for text in ("我說：不要亂發", "你說：這對嗎", "告诉：今天开会取消"):
        assert focus_policy._EXPLICIT_LITERAL_INPUT_GOAL_RE.search(text) is None, text
    assert is_explicit_literal_or_delegated_body("不要亂發", "我說：不要亂發") is False
    assert is_explicit_literal_or_delegated_body("今天開會取消", "告诉：今天开会取消") is False
    for text in ("回覆他：明天見", "告訴她：明天見", "跟他说：你好", "回复他：明天見"):
        assert focus_policy._EXPLICIT_LITERAL_INPUT_GOAL_RE.search(text) is not None, text
    assert is_explicit_literal_or_delegated_body("明天見", "回覆他：明天見") is True

    # Complaint guard accepts exact Simplified/Traditional software words, not hybrid characters.
    assert is_user_meta_complaint_to_ai("這軟體太垃圾了") is True
    assert is_user_meta_complaint_to_ai("这软件太垃圾了") is True
    assert is_user_meta_complaint_to_ai("这软體太垃圾了") is False
    assert is_user_meta_complaint_to_ai("這軟件太垃圾了") is False
    assert is_user_meta_complaint_to_ai("這軟體太垃圾了，幫我回覆他") is False
