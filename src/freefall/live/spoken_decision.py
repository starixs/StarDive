"""Whole final utterances only. Matching a phrase never grants permission by itself."""

import re

_QUIT_AFFIRM_PAT = (
    r"确认退出(?:\s*stardive)?|确定退出(?:\s*stardive)?|"
    r"确定[，,]?退出(?:(?:你)?自己|\s*stardive)?(?:\s*吧)?|"
    r"退出(?:(?:你)?自己|\s*stardive)(?:\s*吧)?|退出(?:\s*吧)?|"
    r"quit(?:\s+stardive|\s+it|\s+yourself)?|exit(?:\s+stardive|\s+now|\s+yourself)?"
)
_SELF_QUIT_AFFIRM = re.compile(rf"({_QUIT_AFFIRM_PAT})[。.!！]?")
_SELF_QUIT_SUMMARY = re.compile(r"(?:退出|\b(?:quit|exit)\b)\s*star\s*dive", re.I)
_QUIT_DENY_PAT = (
    r"不退出?了?|别退出?了?|不要退出?了?|"
    r"(?:不|别|不要)退出?(?:(?:你)?自己|\s*stardive)(?:\s*了)?|"
    r"don'?t\s+(?:quit|exit)(?:\s+(?:stardive|yourself))?"
)
# The client independently checks the action, request id and fresh audio sequence.
# Voice confirmation stays strict (e.g. casual "允许" / "好的" do not trigger voice approval).
_AFFIRM = re.compile(
    r"(允许本次|允許本次|同意|确认|確認|确定|確定|可以|确定执行|確定執行|确认执行|確認執行|继续吧|繼續吧|"
    r"allow once|yes|confirm|go ahead|"
    r"删掉吧|刪掉吧|删除吧|刪除吧|确认删除|確認刪除|确定删除|確定刪除|确定[，,]?删掉吧|確定[，,]?刪掉吧|"
    r"delete it|确认支付|確認支付|确定支付|確定支付|支付吧|付款吧|pay now)[。.!！]?"
)
_DENY = re.compile(
    r"(?:拒绝|拒絕|取消|不允许|不允許|不要|不用了?|算了|别删了?|別刪了?|不要删了?|不要刪了?|别付了?|別付了?|"
    r"不支付|不同意|拒绝执行|拒絕執行|不是|"
    rf"{_QUIT_DENY_PAT}|"
    r"no|cancel|reject|deny|stop)[。.!！]?"
)
# Explicit typed dialogue replies (input.text.append) may also use direct typed confirmations.
_TEXT_AFFIRM = re.compile(
    r"(允许|允許|允许本次|允許本次|同意|确认|確認|确定|確定|可以|好的?|是|是的|行|继续|繼續|继续吧|繼續吧|"
    r"确定执行|確定執行|确认执行|確認執行|"
    r"allow|allow once|approve|yes|confirm|ok|okay|go ahead|"
    r"删掉吧|刪掉吧|删除吧|刪除吧|确认删除|確認刪除|确定删除|確定刪除|确定[，,]?删掉吧|確定[，,]?刪掉吧|"
    r"delete it|确认支付|確認支付|确定支付|確定支付|支付吧|付款吧|pay now)[。.!！]?"
)
_TEXT_DENY = re.compile(
    r"(?:拒绝|拒絕|取消|不允许|不允許|不要|不用了?|算了|停止|别删了?|別刪了?|不要删了?|不要刪了?|别付了?|別付了?|不支付|不同意|拒绝执行|拒絕執行|不是|"
    rf"{_QUIT_DENY_PAT}|"
    r"no|cancel|reject|deny|decline|stop)[。.!！]?"
)


def affirmative(text: str) -> str | None:
    match = _AFFIRM.fullmatch(text.strip().lower())
    return match[1] if match else None


def declined(text: str) -> bool:
    return bool(_DENY.fullmatch(text.strip().lower()))


def _matches_summary(phrase: str, summary: str) -> bool:
    if "删" in phrase or "刪" in phrase or phrase == "delete it":
        return bool(re.search("删除|刪除|删掉|刪掉|废纸篓|廢紙簍|回收站|回收筒|delete|trash", summary, re.I))
    if "付" in phrase or phrase == "pay now":
        return bool(re.search("支付|付款|pay", summary, re.I))
    return True


def agrees_with(text: str, summary: str) -> bool:
    phrase = affirmative(text)
    if not phrase:
        return False
    return _matches_summary(phrase, summary)


def agrees_with_self_quit(text: str, summary: str = "退出 StarDive") -> bool:
    """Resolve spoken approval for a pending StarDive self-quit confirmation."""
    if agrees_with(text, summary):
        return True
    return bool(_SELF_QUIT_SUMMARY.search(summary) and _SELF_QUIT_AFFIRM.fullmatch(text.strip().lower()))


def decide_confirmation(text: str, summary: str) -> bool | None:
    """Resolve an explicit whole-message typed confirmation dialogue reply (`True`/`False`/`None`)."""
    cleaned = text.strip().lower()
    match = _TEXT_AFFIRM.fullmatch(cleaned)
    if match and _matches_summary(match[1], summary):
        return True
    if _TEXT_DENY.fullmatch(cleaned):
        return False
    return None


def decide_self_quit_confirmation(text: str, summary: str = "退出 StarDive") -> bool | None:
    """Resolve an explicit typed confirmation dialogue reply for a pending StarDive self-quit."""
    cleaned = text.strip().lower()
    if decide_confirmation(text, summary) is True:
        return True
    if _SELF_QUIT_SUMMARY.search(summary) and _SELF_QUIT_AFFIRM.fullmatch(cleaned):
        return True
    if _TEXT_DENY.fullmatch(cleaned):
        return False
    return None
