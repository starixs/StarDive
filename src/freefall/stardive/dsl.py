"""StarDive autoregressive plain-text line DSL and incremental stream parser.

Design goals:
- Zero JSON tool-call overhead: each action is one compact plain-text line.
- Model outputs normalized 0-1000 coordinates; client converts to logical points.
- Incremental stream parser emits `begin`, `delta`, `ready`, and `cancelled`
  events so typing and screen drawing start on the first tokens instead of
  waiting for the entire response.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Literal

from ..act.keys import MODIFIERS, normalize_key, parse_combo
from ..commands import _SMART, _unquote
from ..draw import Bad, _quoted
from ..draw import tokens as _draw_tokens

StreamEventKind = Literal["begin", "delta", "ready", "cancelled"]

VERBS = frozenset(
    {
        "open",
        "click",
        "double_click",
        "right_click",
        "move",
        "drag",
        "scroll",
        "type",
        "key",
        "hold_key",
        "release_key",
        "copy",
        "wait",
        "inspect",
        "ask",
        "note",
        "load_history",
        "vfs_list",
        "vfs_read",
        "vfs_search",
        "vfs_patch",
        "draw_box",
        "draw_circle",
        "draw_arrow",
        "draw_line",
        "draw_label",
        "callout",
        "draw_ink",
        "clear",
        "ui",
        "done",
        "answer",
        "quit_self",
        "confirm_allow",
        "confirm_deny",
    }
)

# Verbs that can stream live text/ink deltas before the newline arrives.
STREAMABLE_TEXT_VERBS = frozenset({"type", "draw_label", "callout", "draw_ink", "ask", "note", "done", "answer"})
OVERLAY_VERBS = frozenset(
    {"draw_box", "draw_circle", "draw_arrow", "draw_line", "draw_label", "callout", "draw_ink", "clear"}
)
CALLOUT_TONE_COLORS: dict[str, str] = {
    "info": "#2563eb",
    "warn": "#d97706",
    "error": "#dc2626",
    "ok": "#16a34a",
    "note": "#475569",
}
CALLOUT_TONE_PREFIXES: dict[str, str] = {"warn": "⚠ ", "error": "✕ ", "ok": "✓ "}

_VERB_ALIASES = {
    "dblclick": "double_click",
    "doubleclick": "double_click",
    "double-click": "double_click",
    "rclick": "right_click",
    "rightclick": "right_click",
    "right-click": "right_click",
    "press": "key",
    "hotkey": "key",
    "hold": "hold_key",
    "keydown": "hold_key",
    "release": "release_key",
    "keyup": "release_key",
    "screenshot": "copy",
    "crop": "copy",
    "sleep": "wait",
    "box": "draw_box",
    "circle": "draw_circle",
    "arrow": "draw_arrow",
    "line": "draw_line",
    "label": "draw_label",
    "draw_callout": "callout",
    "ink": "draw_ink",
    "say": "ask",
    # Bilingual verb fallbacks observed in Chinese VLMs (e.g. doubao-seed-2-1-lite)
    "点击": "click",
    "单击": "click",
    "双击": "double_click",
    "右击": "right_click",
    "移动": "move",
    "拖动": "drag",
    "输入": "type",
    "按键": "key",
    "按住": "hold_key",
    "松开": "release_key",
    "截图": "copy",
    "截屏": "copy",
    "复制区域": "copy",
    "等待": "wait",
    "询问": "ask",
    "完成": "done",
    "画框": "draw_box",
    "画圈": "draw_circle",
    "画箭头": "draw_arrow",
    "画线": "draw_line",
    "标注": "draw_label",
    "手绘": "draw_ink",
    "清除": "clear",
    "记录": "note",
}

_DEEPSEEK_POINT_RE = re.compile(
    r"<[|｜]{2}point[|｜]{2}>\s*\[\[\s*([0-9]+)\s*,\s*([0-9]+)\s*\]\]\s*<[|｜]{2}/point[|｜]{2}>"
)
_SEED_POINT_RE = re.compile(
    r'<seed:tool_call>\s*<function\s+name="(click|double_click|right_click|move|drag)">\s*'
    r'<parameter\s+name="point">\s*<point>([^<>]+)</point>\s*</parameter>\s*</function>\s*</seed:tool_call>',
    re.I,
)
_XML_POINT_RE = re.compile(r'<(click|double_click|right_click|move)\s+x="(\d+)"\s+y="(\d+)"\s*/>', re.I)
_SEPARATOR = re.compile(r"\s*,\s*|\s+")
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
_KEY_COMBO_RE = re.compile(r"(?:\+|[^\s+]+(?:\s*\+\s*(?:\+|[^\s+]+))*)")
_OPTION_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_TRAILING_GRID_NOTE_RE = re.compile(r"\s+(?:on\s+0[-–]1000\s+grid\.?|in\s+normalized\s+coords\.?)$", re.I)
_UNSUPPORTED_OVERLAY_FLAGS = frozenset({"keep", "straight"})


@dataclass(frozen=True)
class ActionCommand:
    verb: str
    args: dict[str, Any] = field(default_factory=dict)
    raw: str = ""


@dataclass(frozen=True)
class StreamActionEvent:
    kind: StreamEventKind
    action_id: int
    verb: str
    delta: str = ""
    command: ActionCommand | None = None
    reason: str = ""


def _unwrap_coord_brackets(rest: str) -> str:
    """Strip a single matching `[...]` or `(...)` wrapper (and trailing period) around coordinate arguments."""
    s = rest.strip()
    if s.endswith((".", "。")) and len(s) >= 2 and (s[-2].isdigit() or s[-2] in "])"):
        s = s[:-1].strip()
    if len(s) >= 3 and ((s[0] == "[" and s[-1] == "]") or (s[0] == "(" and s[-1] == ")")):
        return s[1:-1].strip()
    return s


def _coordinates(fields: list[str], count: int) -> list[int] | None:
    if len(fields) != count or not all(re.fullmatch(r"[0-9]{1,4}", field) for field in fields):
        return None
    values = [int(field) for field in fields]
    return values if max(values) <= 1000 else None


def _parse_single_quoted(rest: str) -> str | None:
    q = rest.translate(_SMART).strip()
    toks = _draw_tokens(q)
    return _unquote(toks[0]) if not isinstance(toks, Bad) and len(toks) == 1 and _quoted(toks[0]) else None


def _strip_quotes(s: str) -> str:
    q = s.translate(_SMART).strip()
    return _unquote(q) if _quoted(q) else s.strip()


def parse_ask_payload(raw_text: str) -> tuple[str, list[str]]:
    """Split an optional pipe-delimited choice list from an `ask` question.

    Format: `Question text | Option A | Option B` (2-4 concise options).
    Falls back cleanly to plain question text with empty options when fewer
    than 2 distinct options are present.
    """
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return "", []
    if "|" not in cleaned and "｜" not in cleaned:
        return cleaned, []
    parts = [p.strip() for p in re.split(r"[|｜]", cleaned)]
    question = parts[0]
    seen: set[str] = set()
    options: list[str] = []
    for item in parts[1:]:
        opt = _strip_quotes(item).strip()[:64]
        key = opt.casefold()
        if opt and key not in seen:
            seen.add(key)
            options.append(opt)
            if len(options) >= 4:
                break
    if not question or len(options) < 2:
        return cleaned, []
    return question, options


def resolve_overlay_color(cmd: ActionCommand) -> str | None:
    """Return wire #rrggbb color for a tone-tagged overlay or callout, else None."""
    if tone := cmd.args.get("tone"):
        return CALLOUT_TONE_COLORS.get(str(tone))
    return CALLOUT_TONE_COLORS["info"] if cmd.verb == "callout" else None


def format_callout_text(cmd: ActionCommand) -> str:
    """Attach a lightweight semantic marker for non-default callout tones."""
    text = str(cmd.args.get("text", ""))
    if cmd.verb != "callout":
        return text
    prefix = CALLOUT_TONE_PREFIXES.get(str(cmd.args.get("tone", "")), "")
    return f"{prefix}{text}" if prefix and not text.startswith(prefix.strip()) else text


def _parse_tone(tok: str) -> str | None:
    key, eq, val = tok.partition("=")
    return val.lower() if eq and key.lower() == "tone" and val.lower() in CALLOUT_TONE_COLORS else None


def _is_apostrophe(s: str, i: int, active: str | None) -> bool:
    prev = s[i - 1] if i > 0 else ""
    nxt = s[i + 1] if i + 1 < len(s) else ""
    if prev.isascii() and prev.isalnum() and nxt.isascii() and nxt.isalnum():
        return True
    return (
        active is None and prev.isascii() and prev.lower() == "s" and (not nxt or nxt.isspace() or nxt in ",.;:!?)]}")
    )


def _scan_quote_state(line: str, active: str | None = None) -> str | None:
    """Advance quote state across one line, skipping escapes and apostrophes."""
    s = line.translate(_SMART)
    i = 0
    while i < len(s):
        ch = s[i]
        if active is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == active and not (ch == "'" and _is_apostrophe(s, i, active)):
                active = None
        elif ch == '"' or (ch == "'" and not _is_apostrophe(s, i, active)):
            active = ch
        i += 1
    return active


def _parse_overlay_tail(
    tail: str, *, require_text: bool, allow_unclosed: bool = False
) -> tuple[str | None, str] | None:
    s = tail.translate(_SMART).strip()
    tone: str | None = None

    while s and s[0] not in "\"'":
        parts = s.split(None, 1)
        tok, rem = parts[0], parts[1].strip() if len(parts) > 1 else ""
        if allow_unclosed and not rem and not tail.endswith((" ", "\t")):
            if tok.startswith("@") or "=" in tok or _OPTION_KEY_RE.fullmatch(tok):
                return None
        if "=" in tok:
            if (parsed_tone := _parse_tone(tok)) is None or tone is not None:
                return None
            tone, s = parsed_tone, rem
            continue
        if tok.startswith("@") or (
            tok.lower() in _UNSUPPORTED_OVERLAY_FLAGS and (not rem or rem[0] in "\"'" or "=" in rem.split(None, 1)[0])
        ):
            return None
        break

    if not s:
        return None if require_text else (tone, "")

    if s[0] in "\"'":
        toks = _draw_tokens(s)
        if isinstance(toks, Bad):
            if not allow_unclosed:
                return None
            body = s[:-1] if (len(s) - len(s.rstrip("\\"))) % 2 == 1 else s
            toks = _draw_tokens(body + s[0])
        if isinstance(toks, Bad) or not toks or not _quoted(toks[0]):
            return None
        for extra in toks[1:]:
            if (parsed_tone := _parse_tone(extra)) is None or tone is not None:
                return None
            tone = parsed_tone
        text = _unquote(toks[0])
    else:
        text = s

    if any(not (c.isprintable() or c in "\n\t") for c in text) or (require_text and not text.strip()):
        return None
    return tone, text


def _parse_overlay_command(verb: str, rest: str, raw: str, *, allow_unclosed: bool = False) -> ActionCommand | None:
    count = {"draw_box": 4, "draw_arrow": 4, "draw_circle": 3, "draw_label": 2, "callout": 2}[verb]
    fields = _SEPARATOR.split(rest, maxsplit=count)
    nums = _coordinates(fields[:count], count)
    if nums is None:
        return None
    tail = fields[count] if len(fields) > count else ""
    parsed = _parse_overlay_tail(tail, require_text=verb in ("draw_label", "callout"), allow_unclosed=allow_unclosed)
    if parsed is None:
        return None
    tone, text = parsed
    opt = {"tone": tone} if tone is not None else {}

    if verb == "callout":
        return ActionCommand(verb, {"x": nums[0], "y": nums[1], "tone": tone or "info", "text": text}, raw=raw)
    if verb == "draw_label":
        return ActionCommand(verb, {"x": nums[0], "y": nums[1], "text": text, **opt}, raw=raw)
    if verb == "draw_circle":
        return ActionCommand(
            verb, {"x": nums[0], "y": nums[1], "r": max(4, min(500, nums[2])), "label": text, **opt}, raw=raw
        )
    if verb == "draw_arrow":
        args: dict[str, Any] = dict(zip(("x1", "y1", "x2", "y2"), nums, strict=True))
        if text:
            args["label"] = text
        args.update(opt)
        return ActionCommand(verb, args, raw=raw)

    x, y, w, h = nums
    # Some VLMs (e.g. doubao-seed-2-1-lite) emit (x1, y1, x2, y2) instead of (x, y, w, h).
    # If x + w > 1000 or y + h > 1000 while w > x and h > y, normalize from corners to size.
    if (x + w > 1000 or y + h > 1000) and w > x and h > y:
        w, h = w - x, h - y
    if x < 1000 and x + w > 1000:
        w = max(1, 1000 - x)
    if y < 1000 and y + h > 1000:
        h = max(1, 1000 - y)
    return ActionCommand(verb, {"x": x, "y": y, "w": w, "h": h, "label": text, **opt}, raw=raw)


def parse_dsl_preview(line: str) -> ActionCommand | None:
    """Parse an in-flight streamable overlay line (allowing an unclosed quote)."""
    raw = line.strip()
    if not raw or "\n" in raw or "\r" in raw or raw.startswith(("#", "```")):
        return None
    verb, rest, _ = _command_parts(raw)
    if verb in ("callout", "draw_label"):
        return _parse_overlay_command(verb, rest, raw, allow_unclosed=True)
    return parse_dsl_line(line)


_NO_SPACE_COORD_VERB_RE = re.compile(
    r"^((?:click|double_click|right_click|move|drag|scroll|inspect|copy))([\[(].*[\])][.。]?)$",
    re.I,
)


def _command_parts(raw: str) -> tuple[str, str, str]:
    cleaned = raw.strip("`").strip()
    # Strip leading bullet or numbering like "1. click 500 500" or "- click 500 500".
    cleaned = re.sub(r"^(?:[-*•]\s+|\d+[.)]\s+)", "", cleaned)
    cleaned = _TRAILING_GRID_NOTE_RE.sub("", cleaned).strip()
    if not cleaned:
        return "", "", ""

    if m_ns := _NO_SPACE_COORD_VERB_RE.match(cleaned):
        cleaned = f"{m_ns.group(1)} {m_ns.group(2)}"

    parts = cleaned.split(None, 1)
    verb_word = parts[0].rstrip(":,")
    verb = _VERB_ALIASES.get(verb_word.lower(), verb_word.lower())
    rest = parts[1].strip() if len(parts) > 1 else ""
    return verb, rest, verb_word


_MD_HEADING_RE = re.compile(r"^#{1,6}\s+\S")
_FENCE_LANG_RE = re.compile(r"^```[A-Za-z0-9_.+-]{0,24}$")
_THINK_LINE_RE = re.compile(r"^(?:think(?:\s*[:：]\s*|\s+|$)|THINK\s*[:：]\s*)(.*)$")
_XML_THINK_INLINE_RE = re.compile(r"^\s*<think>(.*?)</think>\s*(.*?)\s*$", re.I)
_XML_THINK_OPEN_RE = re.compile(r"^\s*<think>(.*)$", re.I)
_XML_THINK_CLOSE_RE = re.compile(r"^(.*?)</think>\s*(.*?)\s*$", re.I)


def _unwrap_single_backtick_line(line: str) -> str:
    """Strip one balanced single-backtick wrapper around a line without touching ``` code fences."""
    s = line.strip()
    if len(s) >= 2 and s.startswith("`") and not s.startswith("```") and s.endswith("`") and not s.endswith("```"):
        return s[1:-1].strip()
    return line


def _clean_think_xml_tail(tail: str) -> str:
    t = tail.strip()
    return "" if t == "`" else t
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_THINK_PREFIX_BAD_END_RE = re.compile(r"[:：\"'「『“”’]\s*$")
_THINK_NEGATION_RE = re.compile(
    r"(?:"
    r"不(?:要|用|能|可|得|许|許|必|该|該|应|應|是|需|需要|点|點|按|输|輸|打|开|開|做|去|想|会|會|"
    r"打算|建议|建議|确定|確定|敢|直接|一定|行|妥|对|對|再|复|復|宜|准|準|算|\s|$)|"
    r"别|別|勿|切勿|禁止|无需|無需|无须|無須|并非|並非|"
    r"没(?:有|点|點|用|法|必要|反应|反應|成功|生效|\s|$)|"
    r"沒(?:有|點|用|法|必要|反應|成功|生效|\s|$)|"
    r"先不|暂不|暫不|暂时不|暫時不|还不|還不|还没|還沒|尚未|避免|防止|而不是|而非|"
    r"千万不|千萬不|绝不|絕不|无法|無法|放弃|放棄|取消|跳过|跳過|停止|误触|誤觸|错点|錯點|点错|點錯|"
    r"是否|能否|会不会|會不會|要不要|该不该|該不該|是不是|可能|也许|也許|或许|或許|大概|"
    r"稍后|稍後|等会|等會|之后再|之後再|吗|嗎|？|"
    r"如果|假如|倘若|要是|万一|萬一|"
    r"刚才|剛才|刚点|剛點|已经|已經|已点|已點|试过|試過|上次|上一步|之前|失败|失敗|无效|無效|"
    r"显示|顯示|写着|寫著|提示|日志|日誌|示例|例子|标签|標籤|文本|按钮是|按鈕是|意思是|含义|含義|输出了|輸出了|"
    r"\b(?:not|no|never|none|neither|nor|nothing|nobody|nowhere|"
    r"don['’]?t|doesn['’]?t|didn['’]?t|won['’]?t|wouldn['’]?t|shouldn['’]?t|couldn['’]?t|"
    r"can['’]?t|cannot|mustn['’]?t|needn['’]?t|isn['’]?t|aren['’]?t|wasn['’]?t|weren['’]?t|ain['’]?t|"
    r"avoid|avoiding|refuse|refusing|refrain|forbid|forbidden|prohibit|prohibited|"
    r"cancel|canceled|cancelled|canceling|cancelling|abort|reject|deny|disallow|ignore|undo|suppress|"
    r"block|prevent|stop|skip|skipping|without|instead|except|unless|"
    r"rather\s+than|hold\s+off|wrong|mistake|accidentally|unintended|dangerous|unsafe|risky|bad\s+idea|"
    r"whether|maybe|perhaps|unsure|uncertain|if|might|could|would|probably|possibly|unlikely|doubtful|hesitate|"
    r"should\s+i|could\s+i|can\s+i|would\s+i|do\s+i|"
    r"already|previously|earlier|before|until|after|later|afterwards|eventually|"
    r"tried|failed|missed|last\s+time|says?|quoted?|example|logs?)\b|"
    r"\?"
    r")",
    re.I,
)
_NEVER_SPLIT_THINK_VERBS = frozenset({"confirm_allow", "confirm_deny", "quit_self"})
_EMBEDDED_ACTION_AFTER_THINK_RE = re.compile(
    r"(?:^|\s+)("
    r"(?:click|double_click|right_click|move|drag|scroll|copy)(?:\s*[\[\(]\s*-?\d+(?:[\s,]+-?\d+)+\s*[\]\)]|\s+-?\d+(?:[\s,]+-?\d+)+)[.。]?|"
    r"inspect(?:\s*[\[\(]\s*\d+(?:[\s,]+\d+){1,3}\s*[\]\)]|\s+\d+(?:[\s,]+\d+){1,3})?[.。]?|"
    r"wait\s+\d+[.。]?|"
    r"key\s+[A-Za-z0-9_+.-]+"
    r")$"
)
_EMBEDDED_CJK_TEXT_ACTION_RE = re.compile(
    r"^(.+?)\s+((?:type|open|done|ask|note|clear|hold_key|release_key|draw_box|draw_circle|draw_arrow|draw_line|draw_label|callout)(?:\s+.*|$))$"
)
_EMBEDDED_DELIM_RE = re.compile(r"\s*(?:->|→|[;；|｜\t])\s*")


def parse_think_line(line: str) -> tuple[bool, str]:
    """Recognize an internal zero-side-effect `think` line without swallowing prose labels or list items."""
    raw = line.strip()
    if not raw or "\n" in raw or "\r" in raw:
        return False, ""
    cleaned = raw.strip("`").strip()
    if not cleaned:
        return False, ""
    m = _THINK_LINE_RE.match(cleaned)
    if not m:
        return False, ""
    return True, m.group(1).strip()


def _is_valid_embedded_think_cmd(parsed: ActionCommand | None) -> bool:
    if parsed is None or parsed.verb in _NEVER_SPLIT_THINK_VERBS:
        return False
    if parsed.verb == "key":
        return parse_combo(str(parsed.args.get("combo", ""))) is not None
    return True


def _prefix_blocks_embedded_split(prefix: str) -> bool:
    return bool(_THINK_NEGATION_RE.search(prefix) or _THINK_PREFIX_BAD_END_RE.search(prefix))


def _split_embedded_think_action(thought: str) -> tuple[str, str | None]:
    """If a model omitted the newline after `think ...` and appended a valid DSL action, split it cleanly."""
    if not thought:
        return "", None

    for dm in _EMBEDDED_DELIM_RE.finditer(thought):
        prefix = thought[: dm.start()].strip()
        tail = thought[dm.end() :].strip()
        if not prefix or not tail or _prefix_blocks_embedded_split(prefix):
            continue
        parsed = parse_dsl_line(tail)
        if _is_valid_embedded_think_cmd(parsed):
            return prefix, tail

    m = _EMBEDDED_ACTION_AFTER_THINK_RE.search(thought)
    if m:
        tail = m.group(1).strip()
        prefix = thought[: m.start()].strip()
        if tail and not _prefix_blocks_embedded_split(prefix):
            parsed = parse_dsl_line(tail)
            if _is_valid_embedded_think_cmd(parsed):
                assert parsed is not None
                needs_cjk_prefix = parsed.verb in ("key", "wait") or (parsed.verb == "inspect" and not parsed.args)
                if not needs_cjk_prefix or (prefix and len(prefix) <= 20 and _CJK_RE.search(prefix)):
                    return prefix, tail

    m_txt = _EMBEDDED_CJK_TEXT_ACTION_RE.match(thought)
    if m_txt:
        prefix = m_txt.group(1).strip()
        tail = m_txt.group(2).strip()
        if prefix and len(prefix) <= 20 and _CJK_RE.search(prefix) and not _prefix_blocks_embedded_split(prefix):
            parsed = parse_dsl_line(tail)
            if _is_valid_embedded_think_cmd(parsed):
                return prefix, tail

    return thought, None


def strip_think_lines(text: str, *, leading_only: bool = False) -> str:
    """Remove internal `think` lines and `<think>...</think>` blocks while keeping pure DSL/prose.

    When `leading_only=True`, plain-text `think` lines are stripped only before the first non-think
    content line so natural mid-reply prose lines are never silently dropped.
    """
    if not text:
        return ""
    kept: list[str] = []
    in_think_tag = False
    in_fence = False
    seen_content = False
    for line in text.splitlines():
        stripped = line.strip()
        if not in_think_tag and stripped.startswith("```"):
            in_fence = not in_fence
            seen_content = True
            kept.append(line)
            continue
        if in_fence:
            kept.append(line)
            continue
        if in_think_tag:
            cm = _XML_THINK_CLOSE_RE.match(line)
            if cm:
                in_think_tag = False
                tail = _clean_think_xml_tail(cm.group(2))
                if not tail:
                    continue
                line = tail
                stripped = line.strip()
            else:
                continue
        probe = _unwrap_single_backtick_line(line)
        matched_inline = False
        while im := _XML_THINK_INLINE_RE.match(probe):
            matched_inline = True
            tail = _clean_think_xml_tail(im.group(2))
            if not tail:
                probe = ""
                line = ""
                stripped = ""
                break
            probe = tail
            line = tail
            stripped = line.strip()
        if matched_inline and not line:
            continue
        if _XML_THINK_OPEN_RE.match(probe):
            in_think_tag = True
            continue
        if stripped.startswith("```"):
            in_fence = not in_fence
            seen_content = True
            kept.append(line)
            continue
        if not leading_only or not seen_content:
            is_think, thought = parse_think_line(line)
            if is_think:
                _, tail_cmd = _split_embedded_think_action(thought)
                if tail_cmd:
                    seen_content = True
                    kept.append(tail_cmd)
                continue
        if stripped:
            seen_content = True
        kept.append(line)
    return "\n".join(kept).strip()


def plain_reply(text: str) -> str:
    """Accept a text-only reply (including structured Markdown), never an action, comment, or tool call fragment."""
    cleaned = strip_think_lines(text, leading_only=True)
    if not cleaned:
        return ""
    cleaned_lines = cleaned.splitlines()
    in_fence_trim = False
    trim_at: int | None = None
    for idx, ln in enumerate(cleaned_lines):
        st = ln.strip()
        if st.startswith("```"):
            in_fence_trim = not in_fence_trim
            continue
        if not in_fence_trim and st and not ln[:1].isspace():
            is_th, th_body = parse_think_line(st)
            if (
                is_th
                and _split_embedded_think_action(th_body)[1] is None
                and _remaining_lines_are_non_prose_tail(cleaned_lines[idx + 1 :], allow_actions=False)
            ):
                trim_at = idx
                break
    if trim_at is not None:
        cleaned = "\n".join(cleaned_lines[:trim_at]).strip()
    if not cleaned:
        return ""
    in_fence = False
    fence_lang = ""
    fence_lines: list[str] = []
    has_prose_line = False
    for line in cleaned.splitlines():
        raw = line.strip()
        if raw.startswith("```"):
            if in_fence:
                if raw != "```":
                    return ""
                if (
                    not fence_lang
                    and fence_lines
                    and any(
                        _command_parts(fl)[0] in VERBS
                        or parse_think_line(fl)[0]
                        or _XML_THINK_INLINE_RE.match(_unwrap_single_backtick_line(fl))
                        or _XML_THINK_OPEN_RE.match(_unwrap_single_backtick_line(fl))
                        for fl in fence_lines
                    )
                ):
                    return ""
                fence_lines.clear()
                fence_lang = ""
                in_fence = False
            else:
                if not _FENCE_LANG_RE.fullmatch(raw):
                    return ""
                in_fence = True
                fence_lang = raw[3:].strip()
                fence_lines.clear()
            continue
        if in_fence:
            if raw:
                fence_lines.append(raw)
            continue
        if not raw:
            continue
        if raw.startswith(("<", "{")):
            return ""
        if raw.startswith("#"):
            if not _MD_HEADING_RE.match(raw):
                return ""
            continue
        if _command_parts(raw)[0] in VERBS:
            return ""
        is_th_line, th_body = parse_think_line(raw)
        if is_th_line and _split_embedded_think_action(th_body)[1] is not None:
            return ""
        has_prose_line = True
    if in_fence or not has_prose_line:
        return ""
    return cleaned


def _remaining_lines_are_non_prose_tail(lines: list[str], *, allow_actions: bool = True) -> bool:
    """Return True when every remaining non-blank line is an internal think block (or DSL action if allowed)."""
    in_think = False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if in_think:
            cm = _XML_THINK_CLOSE_RE.match(line)
            if cm:
                in_think = False
                tail = _clean_think_xml_tail(cm.group(2))
                if not tail:
                    continue
                stripped = tail
                line = tail
            else:
                continue
        probe = _unwrap_single_backtick_line(line)
        matched_inline = False
        while im := _XML_THINK_INLINE_RE.match(probe):
            matched_inline = True
            tail = _clean_think_xml_tail(im.group(2))
            if not tail:
                probe = ""
                line = ""
                stripped = ""
                break
            probe = tail
            stripped = tail
            line = tail
        if matched_inline and not stripped:
            continue
        if _XML_THINK_OPEN_RE.match(probe):
            in_think = True
            continue
        is_th, th_body = parse_think_line(stripped)
        if is_th:
            if not allow_actions and _split_embedded_think_action(th_body)[1] is not None:
                return False
            continue
        if allow_actions:
            first_tok = stripped.split(None, 1)[0].lower()
            if first_tok in VERBS and first_tok not in ("done", "answer"):
                parsed = parse_dsl_line(line)
                if parsed is not None and parsed.verb not in ("done", "answer"):
                    continue
        return False
    return True


def extract_multiline_terminal_text(raw_text: str, cmd: ActionCommand) -> str:
    """Recover multi-line Markdown/explanatory text following a terminal `done` or `answer` line.

    `DSLStreamParser` parses one line at a time, so a model emitting:
        done 总结如下：
        1. 第一点
        2. 第二点
    previously lost lines 2..N once the first newline arrived. Collect all trailing
    non-action continuation lines (respecting fenced code blocks) so rich replies reach
    the answer card intact without ever letting trailing actions slip past parsing.
    """
    first = str(cmd.args.get("text", "")).strip()
    if cmd.verb not in ("done", "answer") or not raw_text:
        return first
    lines = raw_text.splitlines()
    target = cmd.raw.strip()
    start_idx: int | None = None
    scan_in_think = False
    scan_in_fence = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not scan_in_think and stripped.startswith("```"):
            scan_in_fence = not scan_in_fence
            continue
        if scan_in_fence:
            continue
        candidate = line
        if scan_in_think:
            cm = _XML_THINK_CLOSE_RE.match(candidate)
            if not cm:
                continue
            scan_in_think = False
            candidate = _clean_think_xml_tail(cm.group(2))
            if not candidate:
                continue
        probe = _unwrap_single_backtick_line(candidate)
        while im := _XML_THINK_INLINE_RE.match(probe):
            probe = _clean_think_xml_tail(im.group(2))
            candidate = probe
        if not candidate:
            continue
        if _XML_THINK_OPEN_RE.match(probe):
            scan_in_think = True
            continue
        if candidate.startswith("```"):
            scan_in_fence = not scan_in_fence
            continue
        if candidate.strip() == target or strip_think_lines(candidate).strip() == target:
            start_idx = idx
            break
    if start_idx is None:
        return first

    tail: list[str] = []
    in_fence = False
    rest_lines = lines[start_idx + 1 :]
    for rel_idx, line in enumerate(rest_lines):
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            tail.append(line)
            continue
        if not in_fence and stripped:
            unwrapped = _unwrap_single_backtick_line(stripped)
            if _XML_THINK_INLINE_RE.match(unwrapped) or _XML_THINK_OPEN_RE.match(unwrapped):
                break
            if (
                not line[:1].isspace()
                and parse_think_line(stripped)[0]
                and _remaining_lines_are_non_prose_tail(rest_lines[rel_idx + 1 :])
            ):
                break
            first_tok = stripped.split(None, 1)[0].lower()
            if first_tok in VERBS and first_tok not in ("done", "answer"):
                parsed = parse_dsl_line(line)
                if parsed is not None and parsed.verb not in ("done", "answer"):
                    break
        tail.append(line)

    while tail and not tail[-1].strip():
        tail.pop()
    if not tail:
        return first
    body = "\n".join(tail).rstrip()
    if not first:
        return body.lstrip("\n")
    return f"{first}\n{body}"


def parse_dsl_line(line: str) -> ActionCommand | None:
    """Parse one plain-text StarDive DSL line into a normalized ActionCommand.

    Returns None for blank lines, comments, markdown fences, or unparseable chatter.
    """
    raw = line.strip()
    if not raw or "\n" in raw or "\r" in raw or raw.startswith(("#", "```")):
        return None

    # Normalize only complete model wrappers, then validate like ordinary DSL.
    verb_word = ""
    if point := _DEEPSEEK_POINT_RE.fullmatch(raw):
        verb, rest = "click", " ".join(point.groups())
    elif seed := _SEED_POINT_RE.fullmatch(raw):
        verb, rest = seed[1].lower(), seed[2].strip()
    elif xml := _XML_POINT_RE.fullmatch(raw):
        verb, rest = xml[1].lower(), f"{xml[2]} {xml[3]}"
    else:
        verb, rest, verb_word = _command_parts(raw)
    if verb not in VERBS:
        return None

    if verb == "drag":
        fields = [f for f in _SEPARATOR.split(_unwrap_coord_brackets(rest)) if f]
        if len(fields) < 4 or len(fields) % 2 != 0 or len(fields) > 80:
            return None
        nums = _coordinates(fields, len(fields))
        if nums is None:
            return None
        args: dict[str, Any] = {"x1": nums[0], "y1": nums[1], "x2": nums[-2], "y2": nums[-1]}
        if len(nums) > 4:
            args["points"] = [[nums[i], nums[i + 1]] for i in range(0, len(nums), 2)]
        return ActionCommand("drag", args, raw=raw)

    if verb in ("click", "double_click", "right_click", "move", "draw_line"):
        keys = ("x1", "y1", "x2", "y2") if verb == "draw_line" else ("x", "y")
        nums = _coordinates(_SEPARATOR.split(_unwrap_coord_brackets(rest)), len(keys))
        if nums is None:
            return None
        return ActionCommand(verb, dict(zip(keys, nums, strict=True)), raw=raw)

    if verb == "scroll":
        fields = _SEPARATOR.split(_unwrap_coord_brackets(rest))
        if len(fields) == 2:
            fields = ["500", "500", *fields]
        coords = _coordinates(fields[:-2], 2)
        if coords is None or not all(re.fullmatch(r"[+-]?[0-9]+", delta) for delta in fields[-2:]):
            return None
        try:
            dx, dy = map(int, fields[-2:])
        except ValueError:
            return None
        return ActionCommand(verb, {"x": coords[0], "y": coords[1], "dx": dx, "dy": dy}, raw=raw)

    if verb == "open":
        # Mac OpenTarget.resolve checks these home folders before installed apps.
        # Allow lowercase `open` even after list/backtick stripping (`1. open Foo`, `` `open Foo` ``)
        # or quoted `Open "Foo"`, while rejecting unquoted capitalized prose ("Open the window").
        if verb_word.lower() != "open" or (verb_word[:1].isupper() and rest[:1].translate(_SMART) not in "\"'"):
            return None
        name = ((_parse_single_quoted(rest) or "") if rest[:1].translate(_SMART) in "\"'" else rest).strip()
        # Tolerate a bare Windows `.exe` suffix (`open chrome.exe` -> `chrome`) without admitting
        # paths, URLs, or other extensions like `.org` / `.sh`.
        if name.lower().endswith(".exe") and len(name) > 4:
            name = name[:-4].strip()
        if not re.fullmatch(r"[^\W_][\w +()-]{0,199}", name) or " ".join(name.split()).casefold() in {
            "home",
            "home folder",
            "desktop",
            "documents",
            "downloads",
            "pictures",
            "music",
            "movies",
            "public",
            "applications",
        }:
            return None
        return ActionCommand(verb, {"text": name}, raw=raw)

    if verb == "copy":
        nums = _coordinates(_SEPARATOR.split(_unwrap_coord_brackets(rest)), 4)
        if nums is None:
            return None
        x, y, w, h = nums
        if (x + w > 1000 or y + h > 1000) and w > x and h > y:
            w, h = w - x, h - y
        if w <= 0 or h <= 0:
            return None
        return ActionCommand("copy", {"x": x, "y": y, "w": w, "h": h}, raw=raw)

    if verb == "type":
        if rest[:1].translate(_SMART) in "\"'":
            text = _parse_single_quoted(rest)
            if text is None:
                # Lowercase type also accepts literal mixed text such as '"hello" world'.
                # An open quote must reach the stream parser's continuation guard.
                if verb_word[:1].isupper() or _scan_quote_state(rest) is not None:
                    return None
                # A quoted value followed by a destination describes an action,
                # not text to insert. Keep apostrophes in literal text intact.
                parts = _draw_tokens(rest.translate(_SMART))
                if not isinstance(parts, Bad) and len(parts) > 2 and parts[1].casefold() in {"in", "into", "on", "to"}:
                    return None
                text = rest
        else:
            text = "" if verb_word[:1].isupper() else rest
        return ActionCommand("type", {"text": text}, raw=raw) if text else None

    if verb == "key":
        if rest[:1].translate(_SMART) in "\"'":
            combo = _parse_single_quoted(rest)
        else:
            raw_combo = rest.rstrip(".")
            if " " in raw_combo and "+" not in raw_combo:
                toks = raw_combo.split()
                if 2 <= len(toks) <= 4 and all(normalize_key(t) in MODIFIERS for t in toks[:-1]):
                    raw_combo = "+".join(toks)
            if verb_word[:1].isupper():
                combo = raw_combo if parse_combo(raw_combo) is not None else ""
            else:
                combo = raw_combo
        return ActionCommand("key", {"combo": combo}, raw=raw) if combo and _KEY_COMBO_RE.fullmatch(combo) else None

    if verb in ("hold_key", "release_key"):
        raw_key = rest.strip().rstrip(".")
        if raw_key[:1].translate(_SMART) in "\"'":
            raw_key = _parse_single_quoted(raw_key) or ""
        toks = raw_key.split()
        if len(toks) != 1:
            return None
        norm = normalize_key(toks[0])
        if norm not in MODIFIERS:
            return None
        return ActionCommand(verb, {"key": norm}, raw=raw)

    if verb == "wait":
        nums = _NUM_RE.search(rest)
        ms = max(0, min(10_000, round(float(nums[0])))) if nums is not None else 300
        return ActionCommand("wait", {"ms": ms}, raw=raw)

    if verb in ("clear", "confirm_allow", "confirm_deny", "quit_self"):
        return ActionCommand(verb, {}, raw=raw) if not rest else None

    if verb == "inspect":
        if not rest:
            return ActionCommand("inspect", {}, raw=raw)
        fields = _SEPARATOR.split(_unwrap_coord_brackets(rest))
        if len(fields) == 2 and (coords := _coordinates(fields, 2)) is not None:
            return ActionCommand("inspect", {"x": coords[0], "y": coords[1]}, raw=raw)
        if len(fields) == 4 and (coords := _coordinates(fields, 4)) is not None:
            x, y, w, h = coords
            if (x + w > 1000 or y + h > 1000) and w > x and h > y:
                w, h = w - x, h - y
            w = min(w, 1000 - x)
            h = min(h, 1000 - y)
            if w <= 0 or h <= 0:
                return None
            return ActionCommand("inspect", {"x": x, "y": y, "w": w, "h": h}, raw=raw)
        return None

    if verb == "load_history":
        nums = _NUM_RE.search(rest)
        if nums is None:
            return None
        return ActionCommand("load_history", {"step_id": int(float(nums[0]))}, raw=raw)

    if verb == "vfs_list":
        return ActionCommand("vfs_list", {}, raw=raw) if not rest else None

    if verb == "vfs_read":
        payload_text = rest.strip()
        if not payload_text:
            return None
        if payload_text.startswith("{"):
            try:
                parsed = json.loads(payload_text)
            except json.JSONDecodeError:
                return None
            if not isinstance(parsed, dict):
                return None
            path_val = parsed.get("path")
            if not isinstance(path_val, str) or not path_val.strip():
                return None
            args_out: dict[str, Any] = {"path": path_val}
            for key in ("start_line", "max_lines"):
                if key in parsed and parsed[key] is not None:
                    val = parsed[key]
                    if type(val) is not int or val < 1:
                        return None
                    args_out[key] = val
            return ActionCommand("vfs_read", args_out, raw=raw)
        toks = _draw_tokens(payload_text.translate(_SMART))
        if isinstance(toks, Bad) or not toks or len(toks) > 3:
            return None
        path_val = _unquote(toks[0]) if _quoted(toks[0]) else toks[0]
        if not path_val.strip():
            return None
        args_out = {"path": path_val.strip()}
        if len(toks) >= 2:
            if not re.fullmatch(r"[1-9][0-9]{0,5}", toks[1]):
                return None
            args_out["start_line"] = int(toks[1])
        if len(toks) == 3:
            if not re.fullmatch(r"[1-9][0-9]{0,3}", toks[2]):
                return None
            args_out["max_lines"] = int(toks[2])
        return ActionCommand("vfs_read", args_out, raw=raw)

    if verb == "vfs_search":
        payload_text = rest.strip()
        if not payload_text:
            return None
        if payload_text.startswith("{"):
            try:
                parsed = json.loads(payload_text)
            except json.JSONDecodeError:
                return None
            if not isinstance(parsed, dict):
                return None
            query_val = parsed.get("query")
            if not isinstance(query_val, str) or not query_val.strip():
                return None
            args_out = {"query": query_val.strip()}
            if "path" in parsed and parsed["path"] is not None:
                if not isinstance(parsed["path"], str) or not parsed["path"].strip():
                    return None
                args_out["path"] = parsed["path"]
            if "max_matches" in parsed and parsed["max_matches"] is not None:
                val = parsed["max_matches"]
                if type(val) is not int or val < 1:
                    return None
                args_out["max_matches"] = val
            return ActionCommand("vfs_search", args_out, raw=raw)
        if payload_text[:1].translate(_SMART) in "\"'" and _scan_quote_state(payload_text) is not None:
            return None
        query_val = _strip_quotes(payload_text).strip()
        return ActionCommand("vfs_search", {"query": query_val}, raw=raw) if query_val else None

    if verb == "vfs_patch":
        payload_text = rest.strip()
        if not payload_text.startswith("{"):
            return None
        try:
            parsed = json.loads(payload_text)
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, dict):
            return None
        path_val = parsed.get("path")
        old_val = parsed.get("old")
        new_val = parsed.get("new")
        if (
            not isinstance(path_val, str)
            or not path_val.strip()
            or not isinstance(old_val, str)
            or not isinstance(new_val, str)
        ):
            return None
        args_out = {"path": path_val, "old": old_val, "new": new_val}
        if "expected_revision" in parsed and parsed["expected_revision"] is not None:
            rev = parsed["expected_revision"]
            if type(rev) is not int or rev < 0:
                return None
            args_out["expected_revision"] = rev
        create_raw = parsed.get("create_if_missing", parsed.get("create", False))
        if type(create_raw) is not bool:
            return None
        if create_raw:
            args_out["create_if_missing"] = True
        return ActionCommand("vfs_patch", args_out, raw=raw)

    if verb == "draw_ink":
        fields = _SEPARATOR.split(rest)
        if len(fields) < 4 or len(fields) % 2:
            return None
        nums = _coordinates(fields, len(fields))
        if nums is None:
            return None
        return ActionCommand(verb, {"points": list(zip(nums[::2], nums[1::2], strict=True))}, raw=raw)

    if verb in ("draw_box", "draw_arrow", "draw_circle", "draw_label", "callout"):
        return _parse_overlay_command(verb, rest, raw)

    if verb == "ask":
        if rest[:1].translate(_SMART) in "\"'" and _scan_quote_state(rest) is not None:
            return None
        question, options = parse_ask_payload(_strip_quotes(rest))
        args: dict[str, Any] = {"text": question}
        if options:
            args["options"] = options
        return ActionCommand("ask", args, raw=raw)

    if verb in ("note", "done", "answer"):
        if rest[:1].translate(_SMART) in "\"'" and _scan_quote_state(rest) is not None:
            return None
        return ActionCommand(verb, {"text": _strip_quotes(rest)}, raw=raw)

    if verb == "ui":
        payload_text = rest.strip()
        if not payload_text.startswith("{"):
            return None
        try:
            parsed = json.loads(payload_text)
        except json.JSONDecodeError:
            return None
        if not isinstance(parsed, dict):
            return None
        return ActionCommand("ui", parsed, raw=raw)

    return None


def parse_dsl_text(text: str) -> list[ActionCommand]:
    """Parse a multi-line DSL output block into ordered commands."""
    parser = DSLStreamParser()
    events = parser.feed(text) + parser.finish()
    return [ev.command for ev in events if ev.kind == "ready" and ev.command is not None]


class DSLStreamParser:
    """Token-level incremental parser emitting begin/delta/ready/cancelled events.

    For streamable verbs (`type`, `draw_label`, `callout`, `draw_ink`, `ask`,
    `note`, `done`), emits `begin` as soon as the verb prefix is seen, then
    `delta` for every fragment arriving before the newline, and `ready` once
    the line completes. Calling `cancel(reason)` emits `cancelled` for any
    in-flight line so the client can stop typing or erase partial screen marks.
    """

    def __init__(self) -> None:
        self._buf = ""
        self._next_id = 1
        self._active_id: int | None = None
        self._active_verb: str | None = None
        self._emitted_len = 0
        self._unclosed_quote: str | None = None
        self._in_think_tag: bool = False
        self._think_tag_buf: list[str] = []
        self.thoughts: list[str] = []

    def feed(self, chunk: str) -> list[StreamActionEvent]:
        events: list[StreamActionEvent] = []
        if not chunk:
            return events

        self._buf += chunk
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            events.extend(self._finish_line(line))

        # Check current incomplete line for early streaming prefix.
        events.extend(self._inspect_partial(self._buf))
        return events

    def finish(self) -> list[StreamActionEvent]:
        events: list[StreamActionEvent] = []
        if self._buf.strip():
            events.extend(self._finish_line(self._buf))
        elif self._active_id is not None:
            events.append(
                StreamActionEvent(
                    kind="cancelled",
                    action_id=self._active_id,
                    verb=self._active_verb or "",
                    reason="eof_incomplete",
                )
            )
            self._reset_active()
        if self._in_think_tag and self._think_tag_buf:
            joined = " ".join(p for p in self._think_tag_buf if p).strip()
            if joined:
                self.thoughts.append(joined)
        self._in_think_tag = False
        self._think_tag_buf.clear()
        self._buf = ""
        self._unclosed_quote = None
        return events

    def cancel(self, reason: str = "nack") -> list[StreamActionEvent]:
        events: list[StreamActionEvent] = []
        if self._active_id is not None:
            events.append(
                StreamActionEvent(
                    kind="cancelled",
                    action_id=self._active_id,
                    verb=self._active_verb or "",
                    reason=reason,
                )
            )
        self._reset_active()
        self._in_think_tag = False
        self._think_tag_buf.clear()
        self._buf = ""
        self._unclosed_quote = None
        return events

    def _reset_active(self) -> None:
        self._active_id = None
        self._active_verb = None
        self._emitted_len = 0

    def _inspect_partial(self, partial: str) -> list[StreamActionEvent]:
        events: list[StreamActionEvent] = []
        if self._unclosed_quote is not None or self._in_think_tag:
            return events
        stripped = partial.lstrip()
        if not stripped or stripped.startswith(("#", "```")) or stripped.lstrip("` ").lower().startswith("<think"):
            return events

        if self._active_id is None:
            m = re.match(r"^([A-Za-z_\u4e00-\u9fff-]+)\s+", stripped)
            if not m:
                return events
            verb = _VERB_ALIASES.get(m.group(1).lower(), m.group(1).lower())
            if verb not in STREAMABLE_TEXT_VERBS:
                return events
            self._active_id = self._next_id
            self._next_id += 1
            self._active_verb = verb
            self._emitted_len = len(m.group(0))
            events.append(StreamActionEvent(kind="begin", action_id=self._active_id, verb=verb))

        if self._active_id is not None and len(stripped) > self._emitted_len:
            delta = stripped[self._emitted_len :]
            self._emitted_len = len(stripped)
            events.append(
                StreamActionEvent(
                    kind="delta",
                    action_id=self._active_id,
                    verb=self._active_verb or "",
                    delta=delta,
                )
            )
        return events

    def _finish_line(self, line: str) -> list[StreamActionEvent]:
        events: list[StreamActionEvent] = []
        if self._in_think_tag:
            cm = _XML_THINK_CLOSE_RE.match(line)
            if cm:
                before = cm.group(1).strip()
                if before:
                    self._think_tag_buf.append(before)
                joined = " ".join(p for p in self._think_tag_buf if p).strip()
                if joined:
                    self.thoughts.append(joined)
                self._think_tag_buf.clear()
                self._in_think_tag = False
                tail = _clean_think_xml_tail(cm.group(2))
                if not tail:
                    return events
                line = tail
            else:
                body = line.strip()
                if body:
                    self._think_tag_buf.append(body)
                return events

        if self._unclosed_quote is not None:
            self._unclosed_quote = _scan_quote_state(line, self._unclosed_quote)
            return events

        probe_line = _unwrap_single_backtick_line(line)
        while im := _XML_THINK_INLINE_RE.match(probe_line):
            inner = im.group(1).strip()
            if inner:
                self.thoughts.append(inner)
            tail = _clean_think_xml_tail(im.group(2))
            if not tail:
                return events
            probe_line = tail
            line = tail
        if om := _XML_THINK_OPEN_RE.match(probe_line):
            self._in_think_tag = True
            inner = om.group(1).strip()
            if inner:
                self._think_tag_buf.append(inner)
            return events

        is_think, thought = parse_think_line(line)
        if is_think:
            prefix, tail_cmd_line = _split_embedded_think_action(thought)
            if prefix:
                self.thoughts.append(prefix)
            if tail_cmd_line is None:
                return events
            line = tail_cmd_line

        cmd = parse_dsl_line(line)
        if cmd is None:
            raw = line.strip()
            if raw and not raw.startswith(("#", "```")):
                self._unclosed_quote = _scan_quote_state(raw)
            if _command_parts(raw)[0] == "open":
                events.append(StreamActionEvent("cancelled", self._next_id, "open", reason="invalid_app_name"))
                self._next_id += 1
            if self._active_id is not None:
                events.append(
                    StreamActionEvent(
                        kind="cancelled",
                        action_id=self._active_id,
                        verb=self._active_verb or "",
                        reason="parse_rejected",
                    )
                )
                self._reset_active()
            return events

        if self._active_id is not None and self._active_verb == cmd.verb:
            # Flush any trailing delta before ready.
            stripped = line.lstrip()
            if len(stripped) > self._emitted_len:
                events.append(
                    StreamActionEvent(
                        kind="delta",
                        action_id=self._active_id,
                        verb=cmd.verb,
                        delta=stripped[self._emitted_len :],
                    )
                )
            action_id = self._active_id
            self._reset_active()
        else:
            action_id = self._next_id
            self._next_id += 1
            events.append(StreamActionEvent(kind="begin", action_id=action_id, verb=cmd.verb))

        events.append(StreamActionEvent(kind="ready", action_id=action_id, verb=cmd.verb, command=cmd))
        return events
