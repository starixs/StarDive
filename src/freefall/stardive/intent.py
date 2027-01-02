"""Pure read-only intent routing for StarDive utterances."""

from __future__ import annotations

import re

from freefall.audio.utterance import clean_transcript

# A bare 别 starts a request or follows a request prefix. It can also end a noun such as 类别.
_DONT = r"(?:不要|不用|不需要|无需|请勿|(?<!\w)(?:请|你|先|千万|暂时|也|就|可){0,3}别)"
_NO_TOUCH = re.compile(
    r"(?:只看不[动点]|只看不操作|只看别动|光看不动|只读|只标注|仅标注|"
    rf"{_DONT}(?:动手|动|操作|(?:替我|帮我)(?:点击?|操作|输入|按|打开|动))|"
    r"\bread[- ]?only\b|\b(?:just|only)\s+(?:look|annotate|show)\b|"
    r"\b(?:don'?t|do\s+not)\s+(?:click|touch|type|act|operate)\b)",
    re.I,
)

# Strip only the forbidden action including a possible button label. Keep the replacement
# in "不要点取消，点确定" or "Don't click Send, select Cancel" for the positive check.
_CLICK = r"(?:点击?|单击|双击|右击|按下?|触?碰)"
_EN_CLICK = r"(?:click|double[- ]?click|right[- ]?click|press)"
_NEGATED_OR_HOWTO = re.compile(
    rf"(?:{_DONT}|怎么|如何)(?:再)?(?:帮我|替我)?"
    rf"(?:(?:把|让)[^，,。；;！？!?\n]{{0,12}}?)?"
    rf"(?:{_CLICK}(?:一下)?(?:这个|那个)?\s*[“\"‘']?)?"
    rf"(?:彻底|直接|完全)?"
    rf"(?:{_CLICK}|打开|启动|切换|切[到回成为]|切(?=\s*(?:2d|3d|[\u4e00-\u9fff]{{0,4}}(?:视图|模式|图层|标签|窗口|页面)))|"
    r"放大|缩小|缩放|全屏|最小化|最大化|刷新|勾选|取消勾选|展开|收起|折叠|导航[到至]?|定位[到至]?|前往|跳转到?|"
    r"输入|写[进入到]|填[写进入到]|复制|导出|粘贴|滚动|拖[动拽]|移动|发送|发给|"
    r"提交|保存|删除|删掉|关闭|关掉|关了|退出|退掉|退了|新建|操作|换成|改成|改一下|选择?)"
    r"|\b(?:don'?t|do\s+not|how\s+(?:to|do\s+i|can\s+i))\s+"
    rf"(?:{_EN_CLICK}\s+(?:the\s+)?[“\"‘']?)?"
    rf"(?:{_EN_CLICK}|open|launch|switch|zoom(?:\s+(?:in|out))?|maximize|minimize|refresh|reload|navigate(?:\s+to)?|"
    r"type|write|fill|paste|scroll|drag|move|send|submit|delete|close|quit|exit|shut\s*down|terminate|select)\b",
    re.I,
)

# An action conditional on the speaker's consent is not authorized yet.
_WAIT_FOR_USER = re.compile(
    rf"(?P<skip>{_DONT}再?|已经?)?(?:"
    r"先问我|(?:^|[先前])[向跟和]我(?:再)?确认(?!过)|"
    r"[向跟和]我(?:再)?确认(?:一下)?(?:[，, ]*(?:然后)?(?:再|才)|后)|"
    r"(?:等(?:待|到)?|收到|得到|取得|征得)(?:我|本人)(?:的)?(?:确认|同意|许可|授权)|"
    r"(?<![帮替给为])我(?:确认|同意|授权)(?:之后|以后|后)[，, ]*(?:再|才))"
)

# Positive desktop action verbs, excluding UI nouns and error descriptions (输入框, 保存按钮, 提交失败).
_UI_OR_ERR = (
    r"(?:确认)?(?:按钮|键|框|法|栏|区|项|窗|弹窗|对话框|提示|菜单|图标|选项|状态|失败|错误|无效|不了|没反应|记录|日志)"
)
_EN_UI_OR_ERR = (
    r"(?:confirmation\s+)?(?:button|icon|box|field|input|dialog|modal|popup|menu|option|error|fail(?:ed|ure)?)"
)
# Sender fields are nouns. Keep the action in 发送人员名单 and 发送人事通知.
_SENDER_LABEL = r"人(?:$|\W|列表|头像|昵称|姓名|名称|分[别开]|逐[个项条])"
_WRITE_INTENT = re.compile(
    rf"(?:点击(?!{_UI_OR_ERR})|单击|双击|右击|点一下|点两下|点开|点进|点选|"
    rf"(?:帮我|替我|直接|然后|再去?)点(?!评|赞)|"
    rf"点(?:这个|那个|这里|那里|左边|右边|中间|第|确定|确认|取消|保存|发送|提交|登录|下一步|继续|重试|关闭|按钮)|"
    rf"打开(?!{_UI_OR_ERR})|启动|切换到?|写[进入到]|填[写进入到]|打[进到字]|粘贴|输入(?!{_UI_OR_ERR})|"
    rf"(?:复制|导出|选择)(?!{_UI_OR_ERR})|换成|改成|改一下|删掉|选(?:第|这个|那个)|按\s*[a-z]|"
    rf"按下|按回车|按一下|滚动|拖[动拽]|移动鼠标|发给|发送(?!{_UI_OR_ERR}|{_SENDER_LABEL})|"
    rf"(?:保存|提交|删除|关闭)(?!{_UI_OR_ERR})|关掉|新建|"
    rf"\b(?:click|double[- ]?click|right[- ]?click|open|launch|switch\s+to|type|write\s+(?:in|into|to)|"
    rf"fill(?:\s+in)?|paste|press|scroll|drag|move\s+(?:the\s+)?(?:mouse|cursor)|"
    rf"send|submit|delete|close|select)\b(?!\s+{_EN_UI_OR_ERR}\b))",
    re.I,
)
_QUIT_WRITE_INTENT = re.compile(
    rf"(?:退出|退掉)(?!{_UI_OR_ERR})|\b(?:quit|exit|shut\s*down|terminate)\b(?!\s+{_EN_UI_OR_ERR}\b)",
    re.I,
)
_DESKTOP_VIEW_ACTION_INTENT = re.compile(
    rf"(?:切[到回成为]|切\s*(?:2d|3d|[\u4e00-\u9fff]{{0,4}}(?:视图|模式|图层|标签|窗口|页面))|"
    rf"(?:放大|缩小|缩放)(?!{_UI_OR_ERR}|镜)|"
    rf"(?:全屏|最小化|最大化|刷新|勾选|取消勾选|展开(?!说说?|讲讲?|解释|介绍|说明|分析|聊聊?)|收起|折叠|"
    rf"导航[到至]|定位[到至]|前往|跳转到)(?!{_UI_OR_ERR})|"
    rf"\b(?:zoom\s+(?:in|out)|switch\s+(?:to|view|mode)|maximize|minimize|refresh|reload|navigate\s+to)\b"
    rf"(?!\s+{_EN_UI_OR_ERR}\b))",
    re.I,
)
_TASK_EXECUTION_ACTION_INTENT = re.compile(
    r"(?:(?:帮我|替我|去|继续)?(?:玩|打)(?:斗地主|麻将|扫雷|五子棋|象棋|植物大战僵尸|游戏|牌)|"
    r"出牌|打牌|叫地主|抢地主|摸牌|碰牌|杠牌|胡牌|标雷|插旗|翻开(?:格子|这[个块])?|"
    r"(?:帮我|替我|去)?(?:订|预订|买)(?:一张|两张|几张|去[^\s，,。]{1,8}的?)?(?:机票|车票|火车票|高铁票|酒店|门票|外卖|咖啡))",
    re.I,
)

# A standalone comment on how something looks or sounds is not permission to act.
# Keep the subject narrow. In 那就用看起来比较亮的, 那 starts an instruction.
_OBSERVATION = re.compile(
    r"(?:（[^（）]{1,24}）)?[嗯哦啊哎，,、…\s]*"
    r"(?:(?:它|[这那][里边个张段行条页首块句幅栏列项]?"
    r"(?:图片|截图|画面|屏幕|页面|窗口|文字|字体|标题|内容|数字|数据|价格|报价|"
    r"表格|列表|按钮|图标|颜色|配色|背景|声音|音频|音乐|视频|选项|[图字歌])?)[，, ]*)?"
    r"(?:看着|[看听](?:起来|上去))"
    r"(?:有(?:一)?点儿?|有些|比较|挺|不?太|很)[\u4e00-\u9fff]{1,2}[了的啊呀哦呢吧。！？…!?.\s]*"
)

# Anchor summaries to the visible scene. A generic request to summarize a document may need navigation.
_SCENE = r"(?:屏幕|画面|页面|当前窗口)"
_READONLY_INTENT = re.compile(
    r"(?:翻译|译成|译为|翻成(?:中文|英文|日文|韩文|汉语|英语|白话)|"
    rf"{_SCENE}.{{0,10}}(?:(?:看[到见]了?|有)些?(?:什么|啥)|总结|概括)|"
    rf"(?:总结|概括|描述).{{0,8}}{_SCENE}|"
    r"告诉我.{0,6}看.{0,5}(?:什么|啥).{0,8}(?:总结|概括)|"
    r"\bwhat\s+(?:can|do)\s+you\s+see\s+on\s+(?:my|the|this)\s+screen\b|"
    r"提词|提个词|怎么回[复答]|怎么回(?:他|她|这句|这条|消息)|帮我想(?:怎么说|怎么回|个回复|句话)|"
    r"解释|解读|说明一下|什么意思|啥意思|为什么(?:会|你的?(?!.*(?:搜|查|找|打开|去浏览器))|.{0,6}(?:报错|失败|无效|没反应|不能|显示|弹))|"
    r"(?:怎么|如何)(?:(?:把|让)[^，,。；;！？!?\n]{0,12}?)?(?:彻底|直接|完全)?(?:做|操作|弄|用|设置|配置|关|关闭|关掉|退|退出|退掉|开|打开|改|修改|删|删除|导出|提交|保存|点|点击|按|输入|使用)|"
    r"(?:教我|告诉我)(?:怎么|如何)|"
    r"指出|指一下|指出来|标出来|标一下|圈出来|圈一下|"
    r"(?<!弹)(?<!对话|输入|搜索|确认|文本|密码|选择|提示|下拉)框出|框一下|"
    r"(?:位置|按钮|图标|菜单|选项|输入框)在哪(?:里|儿)?|"
    r"\b(?:translat(?:e|ion)|telepromp(?:t|ter)|what\s+should\s+i\s+say|how\s+should\s+i\s+reply|"
    r"explain|what\s+does|why\s+(?:is|does|did)|how\s+(?:to|do\s+i|can\s+i)|"
    r"show\s+me\s+(?:how|where)|point\s+(?:out|to)|where\s+(?:is|are))\b)",
    re.I,
)


# The reviewed state or acceptance criteria can name several desktop actions.
# A prohibition can be a complete clause or part of the review request.
_REVIEW_REQUEST = re.compile(
    r"(?:(?:[请請][你您]?|麻[烦煩][你您]?|[帮幫替]我|先)[，, ]*){0,3}"
    r"(?P<only>[只仅僅](?:需要?)?)?(?:核[对對实實查]|[检檢]查|判[断斷]|查[看验驗]|[复覆]核|"
    r"[确確][认認]|看(?:一?下|看)?|[读讀]出)|"
    r"(?:please\s+)?(?:(?:just|only)\s+)?(?:check|verify|inspect|review|assess|look\s+at)\b|"
    r"(?:is|are|was|were|has|have|did)\s+[^?？]*[?？]",
    re.I,
)
_NO_EXECUTION = re.compile(
    r"(?:[请請]?(?:只看(?:不操作|不[执執]行|[不别別][动動])|[只仅僅][读讀](?![出取]))|"
    r"(?:[请請]?先?(?:[暂暫]不|不要?|[别別])|不用|不需要|[无無]需|[请請切]勿|禁止)再?"
    r"(?:[进進]行|[执執]行|[参參][与與]|做|替我|[帮幫]我)?(?:任何)?(?:操作|[执執]行|[动動](?:作|手|(?P<mouse>鼠[标標]|滑鼠))?)|"
    r"\b(?:read\s?-?\s?only|without\s+taking\s+any\s+action|(?:please\s+)?(?:don\s?['’]?\s?t|do\s+not)\s+"
    r"(?:(?:act|operate|execute|touch|interact)(?:\s+anything)?|do\s+anything|"
    r"(?:take|perform)\s+(?:any\s+)?actions?|make\s+(?:any\s+)?changes))\b)"
    r"""(?P<end>[\s，,。.!！?？;；:："'”’」』]*)""",
    re.I,
)
_REVIEW_FOLLOWUP = re.compile(
    r"我?[只仅僅](?:需要?)?(?:知道|告[诉訴]我|回答)|"
    r"(?:[验驗]收)?(?:目[标標]|要求|[标標][准準]|[条條]件)\s*[是为為：:]|"
    r"(?:goal|target|requirements?|acceptance criteria)\s*(?:is\b|are\b|:)",
    re.I,
)
_KEYBOARD_REQUEST = re.compile(r"(?:用|[通透][过過]|按)(?:[键鍵][盘盤]|快捷[键鍵]|[热熱][键鍵])")
# Match the word that modifies the action, never the final character
# alone. A noun immediately before 别执行 (这部分, 那个, 年级, 误差)
# still needs the prohibition even when ASR omits a pause.
_COMPOUND_END = re.compile(
    r"(?:(?<!部)分|(?<![这這那哪每几幾两兩一二三四五六七八九十\d])[个個]|[识識特类類区區性]|"
    r"(?:各|同|不同)[级級]|[无無有]差|"
    # Require an ordering phrase before a qualified 级别. In e.g. 年级别执行
    # the final two words can still mean “grade, do not execute”.
    r"(?:按(?![钮鈕键鍵下])(?:照)?|依[据據]?|根[据據])"
    r"(?:[\u4e00-\u9fff]{1,8}(?<![年班一二三四五六七八九十]))?[级級])"
    r"[别別](?=[执執]行|操作|[动動]作)"
)
# A value must belong to an instruction in the same clause. A question
# (是否输入) or an unmatched quote does not establish an operand.
_QUOTED = r"""(?:“[^“”]*”|‘[^‘’]*’|「[^「」]*」|『[^『』]*』|"[^"]*"|'[^']*')"""
_INPUT_VERB = r"(?:[输輸填写寫键鍵]入|粘[贴貼]|貼上)"
_POSITION = r"(?:[上下左右][侧側方]|[上下]角|[顶頂底中]部|[里裡中内內])"
_ACTION_VALUE = re.compile(
    r"(?:^|[，,。.!！?？;；]|[请請]|[帮幫替]我|(?<!最)[后後]|再|[并並](?:且)?|\b(?:please|and|then)\s+)\s*"
    r"(?:先|直接)?\s*"
    rf"(?:[把将將]\s*(?P<operand>{_QUOTED})(?=\s*{_INPUT_VERB})|"
    rf"(?:[在往]\w{{0,12}}(?:[框栏欄格区區][中里裡内內]?|{_POSITION})(?:直接|先)?)?"
    rf"(?:{_INPUT_VERB}|(?:[把将將]\w{{1,12}})?改[成为為]|\b(?:type(?:\s+in)?|write|paste)\b)"
    rf"\s*(?:[:：]\s*)?(?P<input>{_QUOTED})|"
    r"(?:[点點](?:[击擊选選])?|[单單双雙][击擊]|[选選][择擇]|按下|\b(?:click(?:\s+on)?|select|press)\b(?:\s+the)?)"
    rf"(?:一下)?\s*(?:(?:\w{{1,12}}的|\w{{0,8}}{_POSITION})\s*)?"
    rf"(?P<label>{_QUOTED}|[暂暫]不(?:操作|[执執]行)))",
    re.I,
)
_CLAUSE_BREAKS = tuple("，,。.!！?？;；")


def readonly_instruction(text: str, *, compounds: bool = True) -> str:
    """Mask only the literal span in the copy used by the prohibition checks."""

    def mask(match: re.Match[str]) -> str:
        value = match["operand"] or match["input"] or match["label"]
        if _WAIT_FOR_USER.search(value):
            return match[0]
        # The operand ends the match even when the verb follows it (把“…”输入).
        return match[0][: -len(value)] + "#" * len(value)

    text = _ACTION_VALUE.sub(mask, text)
    if compounds:
        text = _COMPOUND_END.sub(lambda m: m[0][:-1] + "#", text)
    return text


def _is_no_action_review(text: str) -> bool:
    for guard in _NO_EXECUTION.finditer(text):
        # A separate global restriction still applies after an explicit input.
        complete = guard.end() == len(text) or (not guard["mouse"] and bool(guard["end"].strip()))
        if guard.start() == 0:
            if complete:
                return True
            review = text[guard.end() :]
        elif complete or _REVIEW_FOLLOWUP.match(text, guard.end()):
            review = text[: guard.start()]
            if not guard["mouse"] and review.rstrip().endswith(_CLAUSE_BREAKS):
                return True
        else:
            # The restriction may name a specific object, e.g. 不要操作第一行.
            continue
        request = _REVIEW_REQUEST.match(review)
        if not request:
            continue
        # A mouse restriction alone does not cancel a keyboard or view request.
        # Fall through to the existing gates, even when the action is unfamiliar.
        if guard["mouse"]:
            if _WRITE_INTENT.search(review) or _KEYBOARD_REQUEST.search(review):
                continue
            if not request["only"] and (
                _DESKTOP_VIEW_ACTION_INTENT.search(review) or _QUIT_WRITE_INTENT.search(review)
            ):
                continue
        return True
    return False


def is_readonly_intent(text: str | None) -> bool:
    """Keep observation and requests awaiting user consent free of desktop input."""
    cleaned = clean_transcript(text or "")
    if not cleaned:
        return False
    # A waived or already satisfied condition says nothing about other clauses.
    if any(not wait["skip"] for wait in _WAIT_FOR_USER.finditer(cleaned)):
        return True
    cleaned = readonly_instruction(cleaned)
    if _is_no_action_review(cleaned):
        return True
    remaining, excluded = _NEGATED_OR_HOWTO.subn(" ", cleaned)
    if _WRITE_INTENT.search(remaining):
        return False
    if (
        excluded
        and not _NO_TOUCH.search(cleaned)
        and not _READONLY_INTENT.search(cleaned)
        and (
            _QUIT_WRITE_INTENT.search(remaining)
            or _DESKTOP_VIEW_ACTION_INTENT.search(remaining)
            or _TASK_EXECUTION_ACTION_INTENT.search(remaining)
        )
    ):
        return False
    return bool(
        excluded or _NO_TOUCH.search(cleaned) or _OBSERVATION.fullmatch(cleaned) or _READONLY_INTENT.search(cleaned)
    )


_HISTORY_QUERY_RE = re.compile(
    r"(?:(?:上次|之前|刚才|刚刚|前面|先前).{0,10}(?:打开|点|点击|发|写|查|做|执行)了?(?:什么|啥|哪)|"
    r"\bwhat\s+did\s+(?:i|you)\s+(?:open|click|ask|do|send|say)\b)",
    re.I,
)


def has_desktop_action_intent(text: str | None) -> bool:
    """Return True when the utterance explicitly requests a desktop/UI manipulation action."""
    cleaned = clean_transcript(text or "").strip()
    if not cleaned:
        return False
    if is_readonly_intent(cleaned) or is_self_quit_intent(cleaned) or _HISTORY_QUERY_RE.search(cleaned):
        return False
    s = _NEGATED_OR_HOWTO.sub(" ", cleaned)
    return bool(_WRITE_INTENT.search(s) or _QUIT_WRITE_INTENT.search(s) or _DESKTOP_VIEW_ACTION_INTENT.search(s))


_SELF_QUIT_QUESTION_END = re.compile(r"(?:[?？]|(?:吗|么|嘛)[。！!.\s]*)$")
_SELF_QUIT_EXCLUDED = re.compile(
    r"(?:登录|登陆|账号|账户|全屏|模式|然后|接着|之后|以后|并且|以及|再|先|"
    r"\b(?:sign\s*out|log\s*out|logout|signout|account|full\s*screen|and|then|after|before|while)\b)",
    re.I,
)
_SELF_QUIT_LEAD = re.compile(
    r"^(?:(?:请你|请您|麻烦你|麻烦您|你帮我|您帮我|帮我|替我|请|麻烦|现在|直接|立刻|马上)[，,\s]*|"
    r"(?:please|hey|ok|okay|can\s+you|could\s+you|now)[,\s]+)+",
    re.I,
)
_SELF_QUIT_VOCATIVE = re.compile(r"^star ?dive(?=[，,\s]|[\u4e00-\u9fff])[，,\s]*", re.I)
_SELF_QUIT_TRAIL = re.compile(
    r"(?:(?:一下|了吧|吧|啊|呀|呗)|(?:\s+(?:please|now)))+$",
    re.I,
)
_SELF_QUIT_ZH = re.compile(
    r"^(?:"
    r"(?:star ?dive[，,\s]*)?(?:(?:把|让)?(?:你)?自己(?:彻底|直接|完全)?(?:退出|关掉|关闭|退掉|退了|关了)|(?:彻底|直接|完全)?(?:退出|关掉|关闭|退掉)(?:你)?自己|你(?:彻底|直接|完全)?退出|退出你)|"
    r"(?:把|让)\s*star ?dive(?:\s*(?:应用|软件|客户端|程序|app))?\s*(?:彻底|直接|完全)?(?:退出|关掉|关闭|退掉|退了|关了)|"
    r"(?:彻底|直接|完全)?(?:退出|关掉|关闭|退掉)\s*star ?dive(?:\s*(?:应用|软件|客户端|程序|app))?\s*了?|"
    r"star ?dive[，,\s]*(?:彻底|直接|完全)?(?:退出|关掉|关闭|退掉)(?:(?:你)?自己)?\s*了?"
    r")$",
    re.I,
)
_SELF_QUIT_EN = re.compile(
    r"^(?:"
    r"(?:quit|exit|close|shut\s*down|terminate)\s+(?:the\s+)?(?:star ?dive(?:\s+app)?|yourself)|"
    r"star ?dive[,\s]+(?:quit|exit|close|shut\s*down|terminate)(?:\s+yourself)?"
    r")$",
    re.I,
)
_SELF_QUIT_VOCATIVE_ACTION = re.compile(
    r"^(?:(?:彻底|直接|完全)?(?:退出|关掉|关闭|退掉)(?:(?:你)?自己)?\s*了?|"
    r"(?:quit|exit|close|shut\s*down|terminate)(?:\s+yourself)?)$",
    re.I,
)


def is_self_quit_intent(text: str | None) -> bool:
    """Match unambiguous single-step requests asking StarDive to quit itself.

    Rejects ambiguous bare phrases ("退出"/"退出吧"), other apps ("退出微信"),
    account sign-out ("退出登录"/"退出 StarDive 账号"), questions, multi-step
    commands, and negated/how-to read-only phrases.
    """
    cleaned = clean_transcript(text or "").strip()
    if not cleaned or "\n" in cleaned or len(cleaned) > 64:
        return False
    if _SELF_QUIT_QUESTION_END.search(cleaned):
        return False
    if is_readonly_intent(cleaned):
        return False
    if _SELF_QUIT_EXCLUDED.search(cleaned):
        return False
    s = cleaned.replace("’", "'").strip(" .!。！,，")
    s = _SELF_QUIT_LEAD.sub("", s).strip(" .!。！,，")
    s = _SELF_QUIT_TRAIL.sub("", s).strip(" .!。！,，")
    if not s:
        return False
    if _SELF_QUIT_ZH.fullmatch(s) or _SELF_QUIT_EN.fullmatch(s):
        return True
    if m_voc := _SELF_QUIT_VOCATIVE.match(s):
        rest = _SELF_QUIT_LEAD.sub("", s[m_voc.end() :]).strip(" .!。！,，")
        rest = _SELF_QUIT_TRAIL.sub("", rest).strip(" .!。！,，")
        if rest and _SELF_QUIT_VOCATIVE_ACTION.fullmatch(rest):
            return True
    return False


# These references authorize fetching context, never an action or a confirmation.
_HISTORY_REFERENCE = re.compile(
    r"(?:(?:刚才|之前|上次|昨天|前天|上回).{0,8}(?:我让|你|任务|操作|那个|那份|那条|做过|打开过|说过)|"
    r"(?:上一个|上一条|最近的?|历史)(?:任务|指令|请求)|再来一次|再做一遍|"
    r"(?:继续|重新|再)执行(?:(?:这个|那个|刚才|之前|上次)的?)?(?:指令|任务|操作)|"
    r"\b(?:previous (?:task|request)|last time|recent tasks?|do that again|you (?:did|said) earlier)\b)",
    re.I,
)


def references_history(text: str) -> bool:
    return bool(_HISTORY_REFERENCE.search(clean_transcript(text)))


def references_previous_answer(text: str) -> bool:
    """A local follow-up can use the last answer without loading saved tasks."""
    return bool(
        re.search(
            r"^(?:那?它|那他|那她|再详细|再解释|再说一遍|接着说|继续说|具体一点|详细一点|展开说|"
            r"换个说法|说得再|为什么呢|然后呢|tell me more|elaborate|say that again|what about (?:it|that))",
            clean_transcript(text),
            re.I,
        )
    )


# Canonical alias groups so localized CN/EN and shorthand app names match cleanly.
_APP_ALIAS_GROUPS: tuple[tuple[str, ...], ...] = (
    ("计算器", "calculator", "calc"),
    ("微信", "wechat"),
    ("企业微信", "wecom", "wxwork"),
    ("钉钉", "dingtalk"),
    ("飞书", "feishu", "lark"),
    ("备忘录", "notes", "apple notes"),
    ("记事本", "notepad"),
    ("日历", "calendar"),
    ("邮件", "mail"),
    ("访达", "finder"),
    ("资源管理器", "文件资源管理器", "explorer", "file explorer"),
    ("终端", "terminal", "iterm", "iterm2"),
    ("音乐", "music"),
    ("照片", "photos"),
    ("提醒事项", "reminders"),
    ("信息", "messages"),
    ("地图", "maps"),
    ("天气", "weather"),
    ("系统设置", "设置", "系统偏好设置", "system settings", "system preferences", "settings"),
    ("文本编辑", "textedit"),
    ("预览", "preview"),
    ("活动监视器", "activity monitor"),
    ("任务管理器", "task manager"),
    ("快捷指令", "shortcuts"),
    ("播客", "podcasts"),
    ("图书", "books"),
    ("语音备忘录", "voice memos"),
    ("时钟", "clock"),
    ("无边记", "freeform"),
    ("腾讯会议", "tencent meeting", "voov meeting"),
    ("网易云音乐", "neteasemusic", "netease cloud music"),
    ("金山文档", "wps", "wps office"),
    ("剪映", "jianyingpro", "capcut"),
    ("百度网盘", "baidunetdisk"),
    ("阿里云盘", "alipan", "aliyundrive"),
    ("小红书", "xiaohongshu", "rednote"),
    ("抖音", "douyin"),
    ("哔哩哔哩", "b站", "bilibili"),
    ("画图", "mspaint", "paint"),
    ("chrome", "google chrome", "谷歌浏览器"),
    ("edge", "microsoft edge"),
    ("firefox", "火狐", "火狐浏览器"),
    ("safari", "safari浏览器"),
    ("vscode", "vs code", "visual studio code"),
    ("word", "microsoft word"),
    ("excel", "microsoft excel"),
    ("powerpoint", "ppt", "microsoft powerpoint"),
    ("onenote", "microsoft onenote"),
    ("outlook", "microsoft outlook"),
    ("teams", "microsoft teams"),
    ("zoom", "zoom.us", "zoom workplace"),
    ("idea", "intellij idea"),
    ("brave", "brave browser"),
    ("qq音乐", "qqmusic", "qq music"),
    ("qq", "tencent qq"),
)


def _normalize_app_name(name: str) -> str:
    return "".join(name.casefold().removesuffix(".app").removesuffix(".exe").split())


_APP_CANONICAL: dict[str, str] = {}
for _group in _APP_ALIAS_GROUPS:
    _canon = _normalize_app_name(_group[0])
    for _alias in _group:
        _APP_CANONICAL[_normalize_app_name(_alias)] = _canon


def _canonical_app_name(name: str) -> str:
    norm = _normalize_app_name(name)
    return _APP_CANONICAL.get(norm, norm)


_APP_NAME_SUFFIX = re.compile(r"(?:应用|软件|客户端|程序)$")
_EXPLICIT_CATEGORY_SUFFIX = re.compile(r"(?:软件|应用|程序)[。！!.]?$")
_MULTI_STEP_DIRECT_TARGET = re.compile(
    r"然后|接着|再|并|以及|之后|里面|网页|文件|链接|聊天|对话|标签|窗口|这个|那个|这里|那里|"
    r"搜索|点击|输入|发送|新建|创建|删除|下载|导出|第[一二三四五六七八九十\d]|"
    r"\d+\s*[+\-*/=]\s*\d+|"
    r"(?:去|帮|把|给)"
)
_ASCII_APP_PLUS_ZH_TASK = re.compile(r"^[A-Za-z][A-Za-z0-9._+-]{2,}\s*[\u4e00-\u9fff]{2,}")
_INLINE_ZH_ACTION = re.compile(
    r"(?:算|查|写|看|找|发|填|改|做|问|读|搜|点|按|选|录|画|删|关|退|听|播|放|跑|运|编|测|回|启|停|整|导|转|译|截|清|刷|登)"
)
_APP_NOUN_ENDING = re.compile(r"(?:软件|应用|程序|工具|客户端|助手|浏览器)$")


def _known_app_prefixes() -> tuple[str, ...]:
    from freefall import instant

    names = set(_APP_CANONICAL.keys()) | {_normalize_app_name(n) for n in instant._ZH_KNOWN_APPS} | {"浏览器"}
    return tuple(sorted((n for n in names if len(n) >= 2), key=len, reverse=True))


def _has_trailing_task_after_known_app(target: str) -> bool:
    stripped = _APP_NAME_SUFFIX.sub("", target).strip()
    norm = _normalize_app_name(stripped)
    if norm in _APP_CANONICAL:
        return False
    stripped_browser = re.sub(r"(?:浏览器|browser)$", "", stripped, flags=re.I).strip()
    if _ASCII_APP_PLUS_ZH_TASK.match(stripped_browser):
        return True
    for prefix in _known_app_prefixes():
        if norm.startswith(prefix) and len(norm) > len(prefix):
            tail = norm[len(prefix) :]
            # A bare app name followed by extra non-suffix text (e.g. "计算器算16-9",
            # "备忘录写一段文字", "Safari查天气", "浏览器查天气") is a multi-step command.
            if tail not in {"浏览器", "browser", "app", "pro", "plus", "desktop", "mac", "client"}:
                return True
    return False


def voice_clarification(
    text: str, *, open_target: str = "", weak_audio: bool = False, other_action: bool = False
) -> str:
    """Check the current utterance against a proposed action, without inferring a missing target."""
    from freefall import instant
    from freefall.stardive.eou import evaluate_semantic_closure

    words = clean_transcript(text).strip()
    if not words:
        return "weak_audio" if weak_audio else ""
    closure = evaluate_semantic_closure(words)
    if closure.reason == "missing_object" and instant.match(words) is None:
        return "missing_object"
    if not (open_target or other_action) or references_history(words):
        return ""

    # Only compare single, explicit open requests. A multi-step request can
    # legitimately involve several apps. Leave links and screen objects alone.
    command = instant.match(words)
    direct = re.fullmatch(r"(?:请|麻烦)?(?:帮我|给我)?(?:打开|启动|切换到|切到)\s*([\w+ -]{1,48})[。！!.]?", words)
    if command is not None and command.kind == "open" and "://" not in command.text:
        requested = _normalize_app_name(command.text)
    elif (
        direct
        and not _MULTI_STEP_DIRECT_TARGET.search(direct[1])
        and not _has_trailing_task_after_known_app(direct[1])
        and not (
            len(direct[1]) >= 4 and _INLINE_ZH_ACTION.search(direct[1][2:]) and not _APP_NOUN_ENDING.search(direct[1])
        )
    ):
        requested = _normalize_app_name(_APP_NAME_SUFFIX.sub("", direct[1]))
    else:
        return ""
    if other_action:
        return "extra_action"
    proposed = _normalize_app_name(open_target)
    if not requested or requested == proposed or _canonical_app_name(requested) == _canonical_app_name(proposed):
        return ""
    # A category ("translation software", for example) may resolve to a
    # localized application name. It supplies no comparable proper name.
    if _EXPLICIT_CATEGORY_SUFFIX.search(words) and not requested.isascii() and proposed.isascii():
        return ""
    if requested.endswith(("浏览器", "browser")) and instant.is_browser(open_target):
        # The OS can resolve localized browser names differently from ASR.
        if requested in {"浏览器", "browser", "webbrowser"} or not requested.isascii():
            return ""
    return "target_conflict"
