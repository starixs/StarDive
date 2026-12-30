"""Single-task visible controls. Never promote a hint to an actionable table."""

import re
import unicodedata
import uuid
from dataclasses import dataclass
from difflib import SequenceMatcher

from ..commands import Command, parse_line, quote
from ..elements import parse_table
from ..safety.gate import SafetyGate, plain_line
from .action_approval import needs_approval, sensitive_control, sensitive_intent


def read_controls(reply, frame):
    if not isinstance(reply, dict) or reply.get("frame") != [frame.width, frame.height]:
        return None
    token = reply.get("controls_table")
    if not isinstance(token, str) or not re.fullmatch(r"ui_[a-zA-Z0-9-]{1,60}", token):
        return None
    try:
        table = parse_table(dict(reply, table=token, frame_seq=frame.seq))
    except (ValueError, TypeError, AttributeError):
        return None
    if not table or table.truncated or len(table) != len(reply["elements"]):
        return None
    ids = set()
    for element in table.elements.values():
        # The reference is not a field name. Keep actual AX identifiers and
        # aliases visible to the safety gate, including OTP and delete labels.
        ref, _, native = element.pop("id", "").partition("|")
        if not ref or ref in ids:
            return None
        ids.add(ref)
        element["control_ref"] = ref
        if native:
            element["id"] = native
    return table


async def visible_controls(s, frame):
    key = "ui_" + uuid.uuid4().hex
    reply = await s.request(key, "ax.query", 0.35, query_id=key, controls_frame=frame.seq)
    return read_controls(reply, frame)


SEARCH_FIELDS = {"AXSearchField", "search"}
NON_SEARCH_FIELDS = {"AXTextField", "AXTextArea", "field", "textfield", "textarea"}
COMBO_FIELD_ROLES = {"AXComboBox", "combobox"}
FIELDS = SEARCH_FIELDS | NON_SEARCH_FIELDS | COMBO_FIELD_ROLES
BUTTON_ROLES = {"AXButton", "AXMenuButton", "AXPopUpButton", "button", "menubutton", "popup"}
LINK_ROLES = {"AXLink", "link"}
TAB_ROLES = {"AXTab", "tab"}
CHECK_ROLES = {"AXCheckBox", "AXSwitch", "checkbox", "switch"}
RADIO_ROLES = {"AXRadioButton", "radio"}
MENU_ITEM_ROLES = {"AXMenuItem", "menuitem"}
DISCLOSURE_ROLES = {"AXDisclosureTriangle", "disclosure"}
COMBO_ROLES = {"AXComboBox", "AXPopUpButton", "combobox", "popup"}
MENU_BUTTON_ROLES = {
    "AXButton",
    "AXMenuButton",
    "AXPopUpButton",
    "AXMenuItem",
    "button",
    "menubutton",
    "popup",
    "menuitem",
}
ROLES = FIELDS | BUTTON_ROLES | LINK_ROLES | TAB_ROLES | CHECK_ROLES | RADIO_ROLES | MENU_ITEM_ROLES | DISCLOSURE_ROLES

_ROLE_BUCKETS: dict[str, set[str]] = {
    "search": SEARCH_FIELDS,
    "text_field": NON_SEARCH_FIELDS,
    "field": FIELDS,
    "button": BUTTON_ROLES,
    "AXButton": BUTTON_ROLES,
    "link": LINK_ROLES,
    "AXLink": LINK_ROLES,
    "tab": TAB_ROLES,
    "AXTab": TAB_ROLES,
    "check": CHECK_ROLES,
    "radio": RADIO_ROLES,
    "combo": COMBO_ROLES,
    "menuitem": MENU_ITEM_ROLES,
    "menu_button": MENU_BUTTON_ROLES,
}

_UNCHECKED_VALUES = {"0", "false", "off", "unchecked"}
_CHECKED_VALUES = {"1", "true", "on", "checked"}
_TYPING_NEXT_STEP_RE = re.compile(
    r"并|提交|回车|再按|发送|"
    r"(?:[,，；;。]\s*|\s+再|(?:之)?后\s*)(?:点击|点开|点按|单击|点|打开|切换|展开|勾选|取消勾选|按|搜索|查找|确认|确定)"
)


def norm(text):
    return "".join(unicodedata.normalize("NFKC", text).casefold().split())


def _toggle_state(el: dict | None) -> bool | None:
    if not isinstance(el, dict):
        return None
    val = el.get("value")
    if val is None:
        return None
    v = norm(str(val))
    if v in _UNCHECKED_VALUES:
        return False
    if v in _CHECKED_VALUES:
        return True
    return None


@dataclass(frozen=True)
class Request:
    target: str
    side: str = ""
    text: str | None = None
    role: str = ""
    checked: bool | None = None
    raw_target: str = ""
    verb_kind: str = ""

    @classmethod
    def parse(cls, words):
        # Longest polite prefix first: "请" also matches the start of "请你",
        # so listing it first left "你点击设置" behind and rejected the request.
        words = re.sub(r"^(?:请你|请|帮我|麻烦你|你帮我|麻烦|please\s+)*", "", words.strip(), flags=re.I)
        if re.search(
            r"[\r\n？?]|然后|接着|[,，；;]再|再点|并且|并发送|不要|不了|不用|别点|或者|还是|能否|是否|吗[。！]?$", words
        ):
            return None
        checked: bool | None = None
        verb_kind = ""
        typing = re.fullmatch(r"在(.{1,40}?)(?:里|中|内)?(?:输入|键入|填写|填入)\s*(.+)", words)
        if typing:
            name, text = typing.groups()
            if len(text) > 500 or _TYPING_NEXT_STEP_RE.search(text):
                return None
        else:
            m = re.fullmatch(
                r"(点击|点开|点一下|点按|单击|点|勾选|取消勾选|"
                r"切换到(?=.+(?:选项卡|标签页|标签))|"
                r"展开(?=.+(?:菜单|下拉框|选项))|"
                r"click\s+|tap\s+|"
                r"打开(?=.+(?:链接|按钮|选项卡|标签页|菜单|开关)))(?:一下)?\s*(.{1,64})",
                words.rstrip("。！"),
                re.I,
            )
            if not m:
                return None
            verb = m[1].strip().casefold()
            name, text = m[2], None
            if verb == "勾选":
                checked = True
            elif verb == "取消勾选":
                checked = False
            elif verb == "切换到":
                verb_kind = "tab"
            elif verb == "打开":
                verb_kind = "open"
        side = re.match(r"^([左右上下])(?:边|侧|面)(?:的)?", name)
        if side:
            name = name[side.end() :]
        raw_target = norm(name)
        role = ""
        for suffix, kind in [
            ("选项卡", "tab"),
            ("标签页", "tab"),
            ("复选框", "check"),
            ("单选框", "radio"),
            ("下拉框", "combo"),
            ("菜单项", "menuitem"),
            ("输入框", "field"),
            ("对话框", "text_field"),
            ("聊天框", "text_field"),
            ("消息框", "text_field"),
            ("文本框", "text_field"),
            ("搜索框", "search"),
            ("按钮", "button"),
            ("链接", "link"),
            ("开关", "check"),
            ("标签", "tab"),
            ("菜单", "menu_button"),
        ]:
            if name.endswith(suffix):
                if verb_kind == "open" and suffix == "开关":
                    checked = True
                name = name[: -len(suffix)]
                role = kind
                break
        if checked is not None and not role:
            role = "check"
        if not name and role not in {"search", "field", "text_field"}:
            return None
        return cls(
            norm(name),
            side[1] if side else "",
            text,
            role,
            checked=checked,
            raw_target=raw_target if name else "",
            verb_kind=verb_kind,
        )


@dataclass(frozen=True)
class Choice:
    n: int
    uid: str
    role: str
    name: str
    box: tuple

    def same(self, other):
        return (self.uid, self.role, self.name) == (other.uid, other.role, other.name)


@dataclass(frozen=True)
class Proposal:
    request: Request
    options: tuple
    direct: bool = False

    def line(self):
        if not self.direct or len(self.options) != 1:
            return None
        n = self.options[0].n
        return f"type #{n} {quote(self.request.text)}" if self.request.text else f"press #{n}"

    def choose(self, words):
        answer = norm(words).strip("。！!，,")
        if len(self.options) == 1 and answer in {
            "对",
            "是",
            "好的",
            "是的",
            "就是它",
            "对就是它",
            "对，就是这个",
            "对就是这个",
            "就是这个",
            "确认",
            "yes",
            "可以",
            "好",
        }:
            return self.options[0]
        m = re.fullmatch(r"(?:选|点|点击|就要)?第?([一二两三123])(?:个|项)?", answer)
        if m:
            index = "一二三".find(m[1].replace("两", "二")) if not m[1].isdigit() else int(m[1]) - 1
            return self.options[index] if 0 <= index < len(self.options) else None
        if m := re.fullmatch(r"([上下左右])(?:面|边|侧)(?:的)?(?:那个|这个)?", answer):
            return extreme(self.options, m[1])
        return None


def extreme(items, side):
    if len(items) < 2:
        return None
    axis = int(side in "上下")
    low = side in "左上"
    ordered = sorted(items, key=lambda x: x.box[axis] if low else -x.box[axis] - x.box[axis + 2])
    first = ordered[0].box
    if all(
        (first[axis] + first[axis + 2] <= c.box[axis] if low else c.box[axis] + c.box[axis + 2] <= first[axis])
        for c in ordered[1:]
    ):
        return ordered[0]
    return None


def _is_search_like(el: dict) -> bool:
    raw = " ".join(str(el.get(k) or "") for k in ("title", "label", "placeholder", "id", "help"))
    spaced = re.sub(r"([a-z])([A-Z])", r"\1 \2", raw)
    hay = unicodedata.normalize("NFKC", spaced).casefold()
    return bool(re.search(r"搜索|搜尋|查找|(?<![a-z])search", hay))


def _literal_allowed_roles(request: Request) -> set[str]:
    if request.text is not None:
        return FIELDS
    if request.verb_kind == "tab":
        return TAB_ROLES
    if request.checked is not None:
        return CHECK_ROLES
    return ROLES


def choices(request, table, *, literal: bool = False):
    allowed_roles = (
        _literal_allowed_roles(request) if literal else _ROLE_BUCKETS.get(request.role) if request.role else None
    )
    for n, el in table.elements.items():
        role = el["role"]
        if role not in ROLES or el.get("enabled") is False or el.get("dialog") or el.get("layer"):
            continue
        if request.checked is not None and _toggle_state(el) is not (not request.checked):
            continue
        if request.text:
            if role not in FIELDS or el.get("can_type") is False:
                continue
            if not literal and not request.target and role in COMBO_FIELD_ROLES:
                continue
        if not literal and request.role == "search":
            if role not in SEARCH_FIELDS and not (role in NON_SEARCH_FIELDS and _is_search_like(el)):
                continue
        elif not literal and request.role == "text_field":
            if role not in NON_SEARCH_FIELDS or _is_search_like(el):
                continue
        elif allowed_roles is not None:
            if role not in allowed_roles:
                continue
        elif not literal and request.role and request.role != role:
            continue
        if name := (el.get("title") or el.get("label") or el.get("placeholder")):
            yield Choice(n, el["control_ref"], role, name, tuple(el[k] for k in ("x", "y", "w", "h")))


def match_unique_control(words: str, table) -> tuple[Choice, str] | None:
    """Deterministically match a single-step utterance against a visible AX/UIA table.

    Returns `(choice, command_line)` strictly when an unambiguous unique native
    control matches (`proposal.direct and len(proposal.options) == 1`) and passes
    all local safety & field-sensitivity floors. Returns `None` whenever the
    target is absent, ambiguous, fuzzy-only, multi-step, state-ambiguous, or
    sensitive/destructive so the caller falls back cleanly to the visual model
    and confirmation gate.
    """
    if not isinstance(words, str) or table is None or sensitive_intent(words):
        return None
    req = Request.parse(words)
    if req is None:
        return None
    proposal = resolve(req, table)
    line = proposal.line()
    if not line or len(proposal.options) != 1:
        return None
    choice = proposal.options[0]
    el = table.get(choice.n)
    if not isinstance(el, dict) or sensitive_control(el):
        return None
    cmd = parse_line(line, elements=table)
    if not isinstance(cmd, Command):
        return None
    if needs_approval(cmd, "", "", [el], set(), intent_sensitive=False):
        return None
    if req.text is not None:
        fast_el = dict(el, role="AXSearchField") if el.get("role") == "search" else el
        if not plain_line(req.text) or not (
            SafetyGate.fast_field(fast_el) or SafetyGate.fast_field(fast_el, windows_edit=True)
        ):
            return None
    return choice, line


def _live_controls_blocked(s, frame) -> bool:
    if (
        frame is None
        or not getattr(s, "owner", False)
        or getattr(s, "local", False)
        or getattr(s, "stopping", False)
        or getattr(s, "_closed", False)
        or getattr(s, "mode", None) not in ("drive", "background")
        or not {"ax.controls", "ax.query"}.issubset(getattr(s, "capabilities", ()))
        or s.frame_hold(frame) is not None
        or getattr(s, "held", None)
    ):
        return True
    meta = getattr(frame, "meta", None)
    if isinstance(meta, dict) and meta.get("discarded"):
        return True
    st = getattr(s, "state", None)
    if isinstance(st, dict) and "held" in st and (not isinstance(st["held"], list) or bool(st["held"])):
        return True
    return False


async def plan_live_visible_control(s, frame, words: str):
    """Layer 1 entry-level deterministic AX/UIA visible-control lookup for owner Live turns.

    Queries `ax.query(controls_frame=frame.seq)` only when the session is an active owner
    Drive/Background session advertising `{"ax.controls", "ax.query"}` with no held frame
    or held keys/buttons, and `words` parses as a non-sensitive single-step named control utterance.
    Returns `(table, choice, cmd)` with `cmd.args["ax_only"] = False` on a unique exact safe
    match, or `None` to fall back cleanly to the visual model (0 AX IPC on non-control utterances).
    """
    if not isinstance(words, str) or _live_controls_blocked(s, frame) or sensitive_intent(words):
        return None
    if Request.parse(words) is None:
        return None
    table = await visible_controls(s, frame)
    if table is None or _live_controls_blocked(s, frame):
        return None
    matched = match_unique_control(words, table)
    if matched is None:
        return None
    choice, line = matched
    cmd = parse_line(line, elements=table)
    if not isinstance(cmd, Command):
        return None
    cmd.args["ax_only"] = False
    return table, choice, cmd


def resolve(request, table, chosen=None):
    items = list(choices(request, table))
    literal_items = (
        list(choices(request, table, literal=True))
        if request.raw_target and request.raw_target != request.target
        else []
    )
    if chosen:
        pool = items + [c for c in literal_items if not any(c.same(x) for x in items)]
        matched = tuple(c for c in pool if chosen.same(c))
        return Proposal(request, matched, len(matched) == 1)
    exact = [c for c in items if not request.target or norm(c.name) == request.target]
    if literal_items:
        for c in literal_items:
            if norm(c.name) == request.raw_target and not any(c.n == x.n and c.uid == x.uid for x in exact):
                exact.append(c)
    if request.side:
        hit = extreme(exact, request.side)
        if hit:
            return Proposal(request, (hit,), True)
        return Proposal(request, tuple(exact))
    if exact:
        return Proposal(request, tuple(exact), len(exact) == 1)
    near = [c for c in items if request.target and SequenceMatcher(None, request.target, norm(c.name)).ratio() >= 0.66]
    return Proposal(request, tuple(near))


def scope(s):
    return (
        s.voice_context.owner,
        s.mode,
        s._frame_generation,
        s.state.get("frontmost_bundle"),
    )


@dataclass(frozen=True)
class Question:
    task_id: int
    context: tuple
    expires: float
    proposal: Proposal

    def valid(self, s):
        return (
            s.owner
            and self.task_id in s.user_tasks
            and self.task_id in s.asked
            and self.context == scope(s)
            and s.clock.now() < self.expires
            and not s._closed
            and not s.stopping
            and not s.guard_tripped()
        )


def ask(s, proposal):
    if not 1 <= len(proposal.options) <= 3:
        return "请补充控件的名称或所在位置。"
    s.control_question = Question(s.current, scope(s), s.clock.now() + 45, proposal)
    return "请选择目标 " + " ".join(f"#{c.n}" for c in proposal.options)


def proposal_from_model(req, table, text):
    if not re.fullmatch(r"候选(?: #[1-9]\d{0,2}){1,3}", text):
        return None
    nums = [int(part[1:]) for part in text.split()[1:]]
    allowed = {c.n: c for c in choices(req, table)}
    if len(set(nums)) != len(nums) or not all(n in allowed for n in nums):
        return None
    return Proposal(req, tuple(allowed[n] for n in nums))


def folder_options(tokens):
    """Names and filesystem identities stay on the Mac, including on requery."""
    if not isinstance(tokens, list) or not 1 <= len(tokens) <= 3:
        return None
    if any(not isinstance(token, str) or not re.fullmatch(r"pick_[a-zA-Z0-9-]{1,50}", token) for token in tokens):
        return None
    if len(set(tokens)) != len(tokens):
        return None
    return Proposal(Request(""), tuple(Choice(i, t, "folder", "", (0, 0, 1, 1)) for i, t in enumerate(tokens, 1)))
