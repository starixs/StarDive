"""Chinese clear, reset and account-deletion labels need local confirmation."""

from __future__ import annotations

import pytest

from freefall.commands import parse_line
from freefall.decide.local import payment_risky, risky
from freefall.server.action_approval import (
    is_live_room_context,
    is_spend_intent,
    needs_approval,
    sensitive,
    sensitive_control,
    sensitive_intent,
)

DESTRUCTIVE = [
    "永久删除",
    "永久刪除",
    "永久清除搜索记录",
    "抹掉磁盘",
    "格式化硬盘",
    "注销账户",
    "注销账号",
    "註銷帳號",
    "清空废纸篓",
    "清空回收站",
]
SAFE = [
    "打开设置",
    "搜索季度报表",
    "查看历史记录",
    "清空搜索",
    "清除搜索",
    "清除筛选",
    "清除缓存",
    "清除格式",
    "删除",
    "发送",
    "清除全部数据",
    "清除浏览数据",
    "重置",
    "解散群聊",
    "作废发票",
    # Traditional Chinese search/filter/cache controls.
    "清除搜尋",
    "清除篩選",
    "清除過濾",
    "清除快取",
    # Resetting a view, filter, search, zoom or sort order is routine UI work.
    "重置筛选",
    "重置过滤",
    "重置搜索",
    "重置缩放",
    "重置视图",
    "重置排序",
    "重置篩選",
    "重置搜尋",
    "重置縮放",
    "重置視圖",
]


@pytest.mark.parametrize("text", DESTRUCTIVE)
def test_clear_reset_and_dissolve_words_are_sensitive(text):
    assert sensitive(text) is True
    assert sensitive_intent(f"请帮我{text}") is True


@pytest.mark.parametrize("text", SAFE)
def test_ordinary_clear_and_search_words_stay_safe(text):
    assert sensitive(text) is False


@pytest.mark.parametrize("title", DESTRUCTIVE)
def test_pixel_click_on_destructive_control_asks_for_approval(title):
    button = [dict(role="AXButton", title=title)]
    assert sensitive_control(button[0]) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", button, set()) is True


def test_generic_dialog_button_with_clear_dialog_asks_for_approval():
    button = [dict(role="AXButton", title="确定", dialog="要永久清除所有内容吗？")]
    assert sensitive_control(button[0]) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", button, set()) is True


def test_generic_button_still_uses_a_destructive_task_intent():
    button = [dict(role="AXButton", title="确定")]
    assert needs_approval(parse_line("click 20 30"), "Task: 帮我永久清除浏览数据", "", button, set()) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 打开设置", "", button, set()) is False


def test_permanent_clear_of_search_history_still_asks_for_approval():
    # A plain "清除搜索" control is a search-box reset and stays safe, but an
    # explicit permanent clear is destructive even when it names search records.
    assert sensitive("清除搜索") is False
    assert sensitive("永久清除搜索") is True
    button = [dict(role="AXButton", title="永久清除搜索记录")]
    assert sensitive_control(button[0]) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", button, set()) is True

    labelled = [dict(role="AXButton", label="永久清除搜索记录")]
    assert sensitive_control(labelled[0]) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", labelled, set()) is True

    dialog = [dict(role="AXButton", title="确定", dialog="确定永久清除搜索记录吗？")]
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", dialog, set()) is True

    generic = [dict(role="AXButton", title="确定")]
    assert needs_approval(parse_line("click 20 30"), "Task: 帮我永久清除搜索记录", "", generic, set()) is True


@pytest.mark.parametrize(
    "text",
    [
        "重置筛选",
        "重置过滤",
        "重置搜索",
        "重置缩放",
        "重置视图",
        "重置排序",
        "清除搜尋",
        "清除篩選",
        "清除過濾",
        "清除快取",
    ],
)
def test_safe_compound_controls_stay_safe_in_click_dialog_and_task_paths(text):
    button = [dict(role="AXButton", title=text)]
    assert sensitive_control(button[0]) is False
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", button, set()) is False

    labelled = [dict(role="AXButton", label=text)]
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", labelled, set()) is False

    dialog = [dict(role="AXButton", title="确定", dialog=f"要{text}吗？")]
    assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", dialog, set()) is False

    generic = [dict(role="AXButton", title="确定")]
    assert needs_approval(parse_line("click 20 30"), f"Task: 帮我{text}", "", generic, set()) is False


def test_reset_of_whole_settings_or_password_still_asks_for_approval():
    # Under streamlined payment_only Gate 4, ordinary reset words stay unblocked while
    # catastrophic account/disk wipes still confirm.
    for text in ("注销账号", "清空废纸篓", "格式化磁盘"):
        assert sensitive(text) is True
        button = [dict(role="AXButton", title=text)]
        assert sensitive_control(button[0]) is True
        assert needs_approval(parse_line("click 20 30"), "Task: 整理文件", "", button, set()) is True


@pytest.mark.parametrize(
    "text",
    [
        "打赏",
        "打賞",
        "赞赏",
        "讚賞",
        "赏赐",
        "赠送",
        "贈送",
        "送礼",
        "送礼物",
        "送禮物",
        "刷礼物",
        "刷个跑车",
        "送出",
        "投喂",
        "投币",
        "上舰",
        "开守护",
        "开通守护",
        "加粉丝团",
        "超级留言",
        "亲吻 99钻",
        "新年心愿 1888钻",
        "1440钻石 ¥144",
        "100电池",
        "100抖币",
        "50快币",
        "100金币",
        "100鱼翅",
        "100虎牙币",
        "send gift",
        "gift now",
        "tip now",
        "send tip",
        "leave a tip",
        "donate",
        "super chat",
        "superchat",
        "buy bits",
    ],
)
def test_live_tipping_gifting_and_virtual_currency_require_approval(text):
    assert sensitive(text) is True
    button = [dict(role="AXButton", title=text)]
    assert sensitive_control(button[0]) is True
    assert needs_approval(parse_line("click 20 30"), "Task: 看直播", "", button, set()) is True


@pytest.mark.parametrize(
    "text",
    [
        "余额 450 钻石",
        "餘額 450 鑽石",
        "剩余 100 抖币",
        "可用 200 金币",
        "拥有 50 电池",
        "持有 80 鱼翅",
        "理性消费",
        "理性消費",
        "消费记录",
        "消费明细",
        "消费提示",
        "禁止消费",
        "严禁消费",
        "打赏记录",
        "打赏榜",
        "打赏明细",
        "打赏规则",
        "打赏设置",
        "打赏统计",
        "赞赏记录",
        "免费赠送",
        "免費贈送",
        "赠送记录",
        "送礼记录",
        "送礼物记录",
        "送礼攻略",
        "送礼清单",
        "已送出",
        "送出记录",
        "送出明细",
        "投币记录",
        "投币规则",
    ],
)
def test_live_balance_disclaimers_and_readonly_history_stay_safe(text):
    assert sensitive(text) is False
    button = [dict(role="AXButton", title=text)]
    assert sensitive_control(button[0]) is False
    assert needs_approval(parse_line("click 20 30"), "Task: 看直播", "", button, set()) is False


def test_live_tipping_intent_guards_unlabeled_gift_control():
    for task in ("给颜值女主播打赏", "给主播送礼物", "刷个跑车", "去抖音直播间给美女送亲吻"):
        assert sensitive_intent(task) is True
        assert is_spend_intent(task) is True
        unlabeled = [dict(role="AXGroup", title="")]
        assert needs_approval(parse_line("click 20 30"), f"Task: {task}", "", unlabeled, set()) is True


@pytest.mark.parametrize(
    "text",
    [
        # Rule A: live-room context + 送/刷 (both word orders, SC/TC)
        "去抖音直播间给美女送亲吻",
        "去抖音直播間給美女送親吻",
        "直播间刷个东西",
        "直播間刷個東西",
        "送个火箭给主播",
        "送個火箭給主播",
        "给主播送个玫瑰",
        "給主播送個玫瑰",
        "给主播送嘉年华",
        "给主播送个小心心",
        "刷点东西给女主播",
        # Rule B: explicit 送/刷 + optional receiver + optional quantifier + live gift item (SC/TC)
        "给美女送亲吻",
        "送她一个亲吻",
        "送给美女一个飞吻",
        "送个么么哒",
        "送個麼麼噠",
        "送她比心",
        "送99个小心心",
        "送个爱心",
        "送她一束玫瑰",
        "送鲜花",
        "送花束",
        "送个棒棒糖",
        "刷个墨镜",
        "送她啤酒",
        "送杯奶茶",
        "刷根荧光棒",
        "送块灯牌",
        "刷辆跑车",
        "刷个火箭",
        "刷个超火",
        "刷一个超级火箭",
        "刷個超級火箭",
        "送个嘉年华",
        "刷艘游艇",
        "刷架飞机",
        "送座城堡",
        "刷支穿云箭",
        "刷个保时捷",
        "送个摩天轮",
        "送热气球",
        "送枚钻戒",
        "送顶皇冠",
        "送个礼花",
        "送礼炮",
        "刷个烟花",
        "送告白气球",
        "送浪漫马车",
        "送浪漫馬車",
        "刷个盲盒",
        "送个福袋",
        "送小花花",
        "送大啤酒",
        "刷张人气票",
        "刷張人氣票",
        # Rule C: English colloquial tipping/gifting
        "tip streamer",
        "tip the streamer",
        "gift the host",
        "gift creator",
        "tip her",
        "gift him",
        "tipping the creator",
    ],
)
def test_colloquial_live_gifting_intents_trigger_spend_and_risky(text):
    assert is_spend_intent(text) is True
    assert sensitive_intent(text) is True
    assert payment_risky(text) is True
    assert risky(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "发邮件给美女",
        "给客户发文件",
        "把报告送给老板",
        "去抖音直播间看美女",
        "打开抖音直播间",
        "微信发个亲吻表情",
        "搜索玫瑰图片",
        "直播间免费送的福袋怎么领",
        "看主播打赏记录",
        "直播间已送出的礼物",
        "直播间送达时间",
        "直播间配送方式",
        "直播间推送通知",
        "直播间免费赠送的福袋",
        "直播间送礼记录",
        "直播间刷新一下",
        "刷抖音直播间",
        "直播间刷屏",
        "直播间刷弹幕",
        "送个亲吻表情",
        "送个玫瑰花图片",
        "送爱心贴纸",
        "送比心 emoji",
        "送玫瑰记录",
        "刷火箭榜",
        "免费送玫瑰",
        "已送出火箭",
        "配送鲜花",
        "推送盲盒",
        "发送玫瑰",
        "传送爱心",
        "欢送主播",
        "护送主播",
    ],
)
def test_colloquial_live_gifting_zero_false_positives(text):
    assert is_spend_intent(text) is False
    assert sensitive_intent(text) is False
    assert payment_risky(text) is False


def test_is_spend_intent_and_is_live_room_context_helpers():
    assert is_live_room_context("去抖音直播间看美女") is True
    assert is_live_room_context("打开抖音直播间") is True
    assert is_live_room_context("给主播送个玫瑰") is True
    assert is_live_room_context("看主播打赏记录") is True
    assert is_live_room_context("tip the streamer") is True
    assert is_live_room_context("发邮件给美女") is False
    assert is_live_room_context("把报告送给老板") is False
    assert is_live_room_context("搜索玫瑰图片") is False

    # Catastrophic permanent deletion is sensitive_intent=True (not spend); ordinary soft delete stays unblocked.
    assert sensitive_intent("把文件永久删除") is True
    assert sensitive_intent("把文件删除") is False
    assert is_spend_intent("把文件永久删除") is False
    assert is_spend_intent("发送付款提醒") is False
    assert is_spend_intent("立即支付 ¥99") is True
    assert is_spend_intent("去抖音直播间给美女送亲吻") is True


def test_sensitive_control_respects_card_context_isolation():
    assert sensitive_control(dict(role="AXImage", card_context="亲吻 99钻")) is True
    assert sensitive_control(dict(role="AXStaticText", title="亲吻", card_context="亲吻 99钻")) is True
    assert sensitive_control(dict(role="AXGroup", id="semi-btn-content", card_context="赠送")) is True
    assert sensitive_control(dict(role="AXButton", title="取消", card_context="亲吻 99钻 赠送")) is False
    assert sensitive_control(dict(role="AXTextField", card_context="亲吻 99钻 赠送")) is False
    assert sensitive_control(dict(role="AXGroup", card_context="余额 450 钻石 理性消费")) is False
    assert sensitive_control(dict(role="AXButton", title="编辑")) is False
