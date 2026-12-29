"""Whole final utterances only. Matching a phrase never grants permission by itself."""

import re

# The client independently checks the action, request id and fresh audio sequence.
_AFFIRM = re.compile(
    r"(允许本次|允許本次|同意|确认|確認|确定|確定|可以|确定执行|確定執行|确认执行|確認執行|继续吧|繼續吧|"
    r"allow once|yes|confirm|go ahead|"
    r"删掉吧|刪掉吧|删除吧|刪除吧|确认删除|確認刪除|确定删除|確定刪除|确定[，,]?删掉吧|確定[，,]?刪掉吧|"
    r"delete it|确认支付|確認支付|确定支付|確定支付|支付吧|付款吧|pay now)[。.!！]?"
)
_DENY = re.compile(
    r"(?:拒绝|拒絕|取消|不允许|不允許|不要|不用了?|算了|别删了?|別刪了?|不要删了?|不要刪了?|别付了?|別付了?|"
    r"不支付|不同意|拒绝执行|拒絕執行|"
    r"no|cancel|reject|deny|stop)[。.!！]?"
)


def affirmative(text: str) -> str | None:
    match = _AFFIRM.fullmatch(text.strip().lower())
    return match[1] if match else None


def declined(text: str) -> bool:
    return bool(_DENY.fullmatch(text.strip().lower()))


def agrees_with(text: str, summary: str) -> bool:
    phrase = affirmative(text)
    if not phrase:
        return False
    if "删" in phrase or "刪" in phrase or phrase == "delete it":
        return bool(re.search("删除|刪除|删掉|刪掉|废纸篓|廢紙簍|回收站|回收筒|delete|trash", summary, re.I))
    if "付" in phrase or phrase == "pay now":
        return bool(re.search("支付|付款|pay", summary, re.I))
    return True
