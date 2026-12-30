"""Whole final utterances only. Matching a phrase never grants permission by itself."""

import re

# The client independently checks the action, request id and fresh audio sequence.
_AFFIRM = re.compile(
    r"(允许|允许本次|同意|确认|确定|可以|好的|继续|继续吧|确定执行|确认执行|"
    r"allow|allow once|approve|yes|confirm|ok|go ahead|"
    r"删掉吧|删除吧|确认删除|确定删除|确定[，,]?删掉吧|delete it|确认支付|确定支付|支付吧|付款吧|pay now)[。.!！]?"
)
_DENY = re.compile(
    r"(?:拒绝|取消|不允许|不要|不用了?|算了|停止|别删了?|不要删了?|别付了?|不支付|不同意|拒绝执行|"
    r"no|cancel|reject|deny|decline|stop)[。.!！]?"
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
    if "删" in phrase or phrase == "delete it":
        return bool(re.search("删除|删掉|废纸篓|回收站|delete|trash", summary, re.I))
    if "付" in phrase or phrase == "pay now":
        return bool(re.search("支付|付款|pay", summary, re.I))
    return True


def decide_confirmation(text: str, summary: str) -> bool | None:
    """Resolve an explicit whole-message confirmation dialogue reply (`True`/`False`/`None`)."""
    if agrees_with(text, summary):
        return True
    if declined(text):
        return False
    return None
