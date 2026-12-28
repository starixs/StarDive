"""Parse a short reply that selects a numbered option (one-based index).

A disambiguation question can offer any number of choices. The reply may be a
Chinese or Arabic ordinal ("第五个", "第5个", "5", "选项5", "选第五") or an
English ordinal ("fifth", "the fifth one", "5th", "option 5"). The caller
checks the returned index against the number of pending options.

Chinese count phrases with a classifier ("选两项", "请选择3条") are not
ordinals unless there is ordinal wording (第 before the numeral, or 选项).
"""

from __future__ import annotations

import re

_ZH_OPTION = re.compile(
    r"(?:请\s*)?(?P<prefix>选(?:择)?|选项)?\s*"
    r"(?:(?P<ordinal>第)\s*)?(?P<number>[0-9]{1,3}|[零〇一二两三四五六七八九十百千]+)"
    r"(?:\s*(?P<measure>个|项|条|号))?(?:\s*(?P<suffix>选项))?"
)
# "选两项" / "请选择3条" count items; without 第 or 选项 they are not ordinals.
_ZH_COUNT_MEASURES = frozenset({"个", "项", "条"})
_EN_OPTION = re.compile(
    r"(?:the\s+)?(?:(?:option|number|choice)\s+|#)?"
    r"(?:(\d{1,3})(?:st|nd|rd|th)?|([a-z]+))(?:\s+one)?"
)
_EN_ORDINALS = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
    "eleventh": 11,
    "twelfth": 12,
    "thirteenth": 13,
    "fourteenth": 14,
    "fifteenth": 15,
    "sixteenth": 16,
    "seventeenth": 17,
    "eighteenth": 18,
    "nineteenth": 19,
    "twentieth": 20,
}
_ZH_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
_ZH_UNITS = {"十": 10, "百": 100, "千": 1000}


def _zh_number(text: str) -> int | None:
    """Read a Chinese numeral below ten thousand; None when malformed."""
    if not text:
        return None
    total = digit = 0
    last_unit: int | None = None
    zero = False
    for ch in text:
        if ch in _ZH_DIGITS:
            value = _ZH_DIGITS[ch]
            if value == 0:
                if digit or zero:
                    return None
                zero = True
                continue
            if digit:
                return None
            digit = value
        elif ch in _ZH_UNITS:
            unit = _ZH_UNITS[ch]
            if last_unit is not None and unit >= last_unit:
                return None
            if not digit:
                # Only 十 may drop its leading 一 ("十二"); 百 and 千 may not.
                if unit != 10 or zero:
                    return None
                digit = 1
            total += digit * unit
            digit = 0
            last_unit = unit
            zero = False
        else:
            return None
    if digit:
        # "一百五" is 150 in speech and 105 written out; refuse to pick one.
        if last_unit is not None and last_unit >= 100 and not zero:
            return None
        total += digit
    elif zero:
        return None
    return total or None


def option_index(text: str | None) -> int | None:
    """One-based option number named by a short reply, or None."""
    words = " ".join(str(text or "").split()).strip(" ，。！？,.!?…").casefold()
    if not words:
        return None
    match = _ZH_OPTION.fullmatch(words)
    if match is not None:
        raw = match.group("number")
        number = int(raw) if raw.isdigit() else _zh_number(raw)
        if number is None or number <= 0:
            return None
        if match.group("measure") in _ZH_COUNT_MEASURES and not (
            match.group("ordinal") or match.group("prefix") == "选项" or match.group("suffix")
        ):
            return None
        return number
    match = _EN_OPTION.fullmatch(words)
    if match is not None:
        if match.group(1) is not None:
            number = int(match.group(1))
        else:
            number = _EN_ORDINALS.get(match.group(2))
        return number if number is not None and number > 0 else None
    return None
