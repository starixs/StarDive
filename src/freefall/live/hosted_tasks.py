"""Raixis speech can request a planner turn, never supply executable actions."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass


def interaction(text: str) -> str:
    """Recognise bounded read-only requests and unresolved references, never grant an action."""
    words = re.sub(r"[，,。！？?!、…\s]", "", text)
    if re.fullmatch(
        r"(?:请问|請問|告诉我|告訴我)?(?:你|任务|任務|当前任务|當前任務)?(?:现在|現在|目前)?"
        r"(?:做到哪(?:里|裡|儿|兒|一步)?了|进展如何|進展如何|进度(?:怎么样了?|如何)|進度(?:怎麼樣了?|如何)|"
        r"什么进度了?|什麼進度了?|完成了吗|完成了嗎|做完了吗|做完了嗎)",
        words,
    ):
        return "progress"
    if re.fullmatch(
        r"(?:(?:不是|不对|不對|不要)(?:这个|這個|那个|那個)?)?"
        r"(?:是|要|换成|換成|切换到|切換到|切换|切換|打开|打開|进入|進入|帮我打开|幫我打開)?"
        r"(?:刚才|剛才|之前|旁边|旁邊|隔壁|另外|另一个|另一個)(?:的)?(?:那个|那個|这个|這個|一个|一個)?(?:文件夹|文件夾|資料夾|目录|目錄|窗口|視窗)?",
        words,
    ):
        return "clarify_target"
    return ""


def explicit_switch(text: str) -> bool:
    return bool(
        re.match(
            r"^(?:请|請|帮我|幫我|麻烦|麻煩|先|现在|現在|你|[，,\s])*"
            r"(?:停(?:止|下|一下)|取消|别做了|別做了|不用做了|改(?:为|為|成|做)|换成|換成|stop\b|cancel\b|instead\b)",
            text.strip(),
            re.I,
        )
    )


_STANDALONE_VERBS_ZH = (
    "打开",
    "打開",
    "进入",
    "進入",
    "双击",
    "雙擊",
    "单击",
    "單擊",
    "右击",
    "右擊",
    "点击",
    "點擊",
    "点一下",
    "點一下",
    "点开",
    "點開",
    "轻点",
    "輕點",
    "点",
    "點",
    "搜索",
    "搜尋",
    "查找",
    "查看",
    "切换到",
    "切換到",
    "切换",
    "切換",
    "展示",
    "演示",
    "标注",
    "標註",
    "圈出",
    "框选",
    "框選",
    "画圈",
    "畫圈",
    "画箭头",
    "畫箭頭",
    "教我",
    "输入",
    "輸入",
    "打字",
    "填写",
    "填寫",
    "填入",
    "写入",
    "寫入",
    "键入",
    "鍵入",
    "发送",
    "發送",
    "回复",
    "回覆",
    "按下",
    "按",
    "滚动",
    "滾動",
    "滑动",
    "滑動",
    "拖动",
    "拖動",
    "拖拽",
    "拖曳",
    "选择",
    "選擇",
    "选中",
    "選中",
    "勾选",
    "勾選",
    "新建",
    "创建",
    "創建",
    "启动",
    "啟動",
    "关闭",
    "關閉",
    "关掉",
    "關掉",
    "展开",
    "展開",
    "收起",
    "返回",
    "刷新",
    "撤销",
    "撤銷",
    "复制",
    "複製",
    "粘贴",
    "貼上",
    "粘貼",
    "剪切",
    "导出",
    "匯出",
    "導出",
    "保存",
    "儲存",
    "删除",
    "刪除",
    "删掉",
    "刪掉",
    "提交",
)
# Longest first, without regex backtracking: "点击" alone must not fall back
# to verb "点" with target "击" (same for 点开, 按下, 切换到).
_ZH_VERBS_BY_LENGTH = tuple(sorted(_STANDALONE_VERBS_ZH, key=len, reverse=True))
_ZH_VERBS_PATTERN = "|".join(_STANDALONE_VERBS_ZH)
# Multiword verbs are kept as whole entries so "fill in" alone has no target
# instead of capturing "in" as the target (same for "switch to", "search for").
_STANDALONE_VERBS_EN = (
    "open",
    "double-click",
    "double click",
    "right-click",
    "right click",
    "click",
    "drag",
    "launch",
    "show",
    "find",
    "search for",
    "type",
    "enter",
    "write",
    "input",
    "send",
    "reply",
    "press",
    "scroll",
    "select",
    "switch to",
    "fill in",
    "fill",
    "save",
    "delete",
    "export",
    "refresh",
    "create",
    "close",
    "copy",
    "paste",
)
_EN_VERBS_BY_LENGTH = tuple(sorted(_STANDALONE_VERBS_EN, key=len, reverse=True))
_EN_TARGET_PARTICLES = frozenset({"in", "on", "to", "at", "for", "into", "up", "down", "off", "out", "over"})
# A short direction after scroll, or an arrow-key name after press, is the
# whole target ("scroll down", "press Up"). Any other bare particle after an
# English verb is a dangling phrasal-verb tail ("click in", "fill in on").
_EN_PARTICLE_TARGETS = {
    "scroll": frozenset({"up", "down", "left", "right", "top", "bottom"}),
    "press": frozenset({"up", "down", "left", "right"}),
}
# A question without punctuation ("右击哪个") is still a question, not a target.
_QUESTION_TARGET = re.compile(
    r"^(?:哪(?:个|個|些|里|裡|儿|兒|边|邊|位|种|種|一个|一個|一些|一边|一邊)?|"
    r"什么|什麼|啥|谁|誰|怎么|怎麼|怎样|怎樣|如何|为什么|為什麼|为何|為何|多少|几|幾|第(?:几|幾)(?:个|個)?)"
    r"(?:的|啊|呀|呢|吧|嘛)?$"
)
# A report that the last action failed is feedback, not a new instruction.
_FAILURE_REPORT = re.compile(
    r"(?:没反应|沒反應|没成功|沒成功|没效果|沒效果|没生效|沒生效|没作用|沒作用|不好用|不能用|不行|"
    r"失败|失敗|报错|報錯|出错|出錯|卡住|卡死|崩溃|崩潰|挂了|掛了|坏了|壞了|"
    r"\b(?:failed|doesn't work|didn't work|not working|no response|won't work))$",
    re.I,
)


def standalone_request(text: str, *, scoped=False) -> bool:
    """Only reclassify an explicit, independent instruction, never an anaphoric fragment."""
    words = text.strip().rstrip("。.!！").strip()
    if re.search(
        r"[？?]|(?:吗|嗎|么|麼|呢|了吗|了嗎|没有|沒有|没|沒|了)$|"
        r"(?:刚才|剛才|上次|之前|重试|重試|再试|再試|继续|繼續|同样|同樣|还是|還是|一次|它|"
        r"这个|這個|那个|那個|上一个|上一個|下一个|下一個)",
        words,
    ) or _FAILURE_REPORT.search(words):
        return False
    if scoped:
        # An explicit location may precede the same standalone action. This
        # check never rewrites the transcript passed to the planner.
        if re.search(
            r"不要|不用|别|別|不能|不想|禁止|取消|是否|能否|怎么|怎麼|如何|为什么|為什麼|可不可以|能不能|如果|假如|或者|[。！？；]",
            words,
        ):
            return False
        words = re.sub(
            r"^((?:(?:请|請|帮我|幫我|麻烦|麻煩|你|再|然后|然後|现在|現在|接着|接著|，|,|\s))*)"
            rf"(?:在|从|從|用|通过|通過|往|向)[\w -]{{1,30}}?[，,]?\s*(?={_ZH_VERBS_PATTERN})",
            r"\1",
            words,
        )
    prefix = re.match(
        r"(?:(?:请|請|帮我|幫我|麻烦|麻煩|你|再|然后|然後|现在|現在|接着|接著|please|，|,|\s)*)", words, re.I
    )
    after = words[prefix.end() :]
    verb = None
    zh_target = next((after[len(v) :] for v in _ZH_VERBS_BY_LENGTH if after.startswith(v)), None)
    if zh_target is not None:
        target = zh_target.strip().lower()
    else:
        rest = None
        lowered = after.lower()
        for verb in _EN_VERBS_BY_LENGTH:
            if lowered.startswith(verb):
                tail = after[len(verb) :]
                if tail == "" or tail[0].isspace():
                    rest = tail
                    break
        if rest is None:
            return False
        target = rest.strip().lower()
    if _QUESTION_TARGET.match(target):
        return False
    if verb is not None and target in _EN_TARGET_PARTICLES and target not in _EN_PARTICLE_TARGETS.get(verb, ()):
        return False
    return target not in {
        "",
        "了",
        "一下",
        "文件夹",
        "文件夾",
        "資料夾",
        "它",
        "it",
        "this",
        "that",
        "again",
    } and not re.search(r"\b(it|that|this|again|same|previous)\b", target)


@dataclass(frozen=True)
class Utterance:
    text: str
    mode: str
    scope: tuple
    frame_generation: int
    job: object
    task_id: int | None
    owner: str | None
    serial: int


class HostedTasks:
    """One-shot authority created only by accepted ASR, scoped to one desktop."""

    def __init__(self, agent):
        self.serial = 0
        self.agent = agent
        self.s = agent.s
        self.submitting: Utterance | None = None
        self.pending: Utterance | None = None
        self.ready: Utterance | None = None
        self.responding = False
        self.audio = bytearray()
        self.audio_overflow = False
        self.resume = asyncio.Event()
        self.resume.set()

    def discard_output(self):
        self.audio.clear()
        self.audio_overflow = False
        self.agent.agent_text = ""

    def buffer_audio(self, pcm):
        # A late tool call can invalidate the entire reply. Limit provisional
        # PCM to 90 seconds, falling back to the caption rather than a suffix.
        if self.audio_overflow:
            return
        if len(self.audio) + len(pcm) > 90 * 24000 * 2:
            self.audio.clear()
            self.audio_overflow = True
            return
        self.audio.extend(pcm)

    def clear(self):
        self.serial += 1
        self.discard_output()
        self.pending = self.ready = self.submitting = None
        self.responding = False
        self.resume.set()

    def heard(self, text):
        self.serial += 1
        self.ready = None
        s = self.s
        self.pending = Utterance(
            text, s.mode, self.agent._scope(), s._frame_generation, s.job, s.current, s.voice_context.owner, self.serial
        )
        if s.turn_busy():
            self.resume.clear()

    def begin(self, from_speech):
        self.discard_output()
        self.ready = self.pending if from_speech else None
        self.pending = None
        self.responding = False

    def current(self, turn):
        s = self.s
        return (
            turn.serial == self.serial
            and s.live is self.agent
            and not self.agent.closed
            and not s._closed
            and not s.guard_tripped()
            and not s.stopping
            and s.voice_context.owner == turn.owner
            and s.mode == turn.mode == self.agent._mode
            and self.agent._scope() == turn.scope
            and s._frame_generation == turn.frame_generation
            and s.job is turn.job
        )

    async def submit(self, op: str):
        turn, self.ready = self.ready, None
        if turn is None or op not in ("start", "supplement", "replace"):
            return {"ok": False, "error": "no_current_request"}
        s = self.s
        self.responding = True
        try:
            if not self.current(turn):
                return {"ok": False, "error": "task_changed" if turn.serial == self.serial else "no_current_request"}
            if local := interaction(turn.text):
                return {"ok": False, "error": local}
            revision = None
            # The UI can already show a terminal state while the final task
            # list is draining. Never cancel that job or steal another turn.
            await s.wait_finishing_job()
            if not self.current(turn):
                return {"ok": False, "error": "task_changed" if turn.serial == self.serial else "no_current_request"}
            if s.turn_busy():
                if (
                    op == "start"
                    or (op == "replace" and not explicit_switch(turn.text))
                    or turn.task_id is None
                    or turn.task_id != s.current
                ):
                    return {"ok": False, "error": "busy"}
                if op == "supplement":
                    revision = turn.task_id
                # Stop the old planner before admitting the revision. No queued
                # coordinate or pending approval belongs to the next plan.
                await s.emit("live.activity", who="agent", active=True, cancel_actions=True)
                if not self.current(turn) or s.current != turn.task_id:
                    return {"ok": False, "error": "task_changed"}
                unconfirmed = s.sent_cmd_id in s.pending
                if s.job and not s.job.done():
                    s.job.voice_cause = op
                await s.stop(notify=unconfirmed)
                if unconfirmed:
                    return {"ok": False, "error": "unconfirmed_input"}
            elif op != "start":
                if not standalone_request(turn.text, scoped=True) or s.sent_cmd_id in s.pending:
                    return {"ok": False, "error": "needs_clarification"}
            if not self.current(turn):
                return {"ok": False, "error": "task_changed"}
            s.request_pointer = None
            self.submitting = turn
            outcome = await s.start(turn.text, key=revision, voice_turn=turn)
            return {"ok": True, "state": "submitted", "task_id": outcome["task_id"]}
        finally:
            if self.submitting is turn:
                self.submitting = None
            if turn.serial == self.serial:
                self.resume.set()
