"""Task boundaries for full-display Windows Drive. Never resolve or launch apps here."""

import re
import unicodedata


def literal(value: str) -> str:
    return unicodedata.normalize("NFC", value.strip()).casefold()


def relative_target(name: str) -> bool:
    """A position in a view is not a literal application name."""
    return bool(
        re.search(
            r"第\s*[0-9零〇一二两兩三四五六七八九十百千]+\s*"
            r"(?:个|個|项|項|条|條|张|張|行|列|幅|页|頁|段|部|款|组|組|位|篇|份|首|排|$)"
            r"|(?:最左|最右|上面|下面|左边|左邊|右边|右邊|当前页|當前頁|列表里|列表裡|列表裏"
            r"|页面上|頁面上|倒数|倒數|最后一|最後一|这一|這一|那一)"
            r"|\b(?:first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|last|\d+(?:st|nd|rd|th))\b",
            name,
            re.I,
        )
    )


def activation_goal(task: str) -> str | None:
    """Only a standalone foreground request. Unknown clauses stay multi-step.

    Unlike Instant, this never produces a command or skips the planner/gate.
    The literal target must also be resolved independently by Windows.
    """
    parts = [p.strip() for p in re.split(r"[,，。；;！!\n]+", task.strip().rstrip(".")) if p.strip()]
    if not parts:
        return None
    head = re.sub(r"^(?:(?:请|請|帮我|幫我|麻烦|麻煩|只要?|please\b|just\b)\s*)+", "", parts[0], flags=re.I)
    match = re.fullmatch(
        r"(?:(?:打开|打開|开启|開啟|启动|啟動|切换?到|切換?到|唤起|喚起)\s*"
        r"|(?:open|launch|switch to|activate)\s+|把|将|將)"
        r"(?:系统自带的?|系統自帶的?|应用程序|應用程式|应用|應用|软件|軟體|程式|the app )*\s*(.+?)"
        r"(?:调到前台|調到前台|切换到前台|切換到前台|切到前台|置于前台|置於前台|带到前台|帶到前台)?",
        head,
        re.I,
    )
    if not match or (head.startswith(("把", "将", "將")) and not head.endswith("前台")):
        return None
    name = match[1].strip()
    if name and (name[0], name[-1]) in {("「", "」"), ("“", "”"), ('"', '"'), ("'", "'")}:
        name = name[1:-1].strip()
    if not re.fullmatch(r"[\w+& -]{1,80}", name) or re.search(
        r"后|後|并|並|接着|接著|再|点击|點擊|输入|輸入|发送|發送|发消息|發消息|發訊息|搜索|搜尋|"
        r"文件|檔案|文件夹|文件夾|資料夾|网页|網頁|网站|網站|目录|目錄|路径|路徑|按下|帮我|幫我|完成|新建|"
        r"\b(?:and|then|after|with|in|folder|file|website|to|using)\b",
        name,
        re.I,
    ):
        return None
    if relative_target(name):
        return None
    target = re.escape(name)
    for clause in parts[1:]:
        # Allow constraints on the activation itself, never discard another positive request.
        if not re.fullmatch(
            r"(?:打开|打開|开启|開啟|启动|啟動|切换|切換)?(?:成功|完成)?(?:之?后|之?後)?(?:就|即|立即|直接)?"
            r"(?:结束|結束|停止|返回|即可|就好)|"
            r"(?:不要|不用|无需|無需|禁止|不做)(?:再)?(?:点击|點擊|输入|輸入|操作|其他动作|其他動作|其他操作|计算|計算)"
            r"(?:或输入|或輸入)?|"
            r"(?:保持|让|讓)(?:它|该应用|該應用)?在前台|只(?:打开|打開|开启|開啟|启动|啟動)它|"
            rf'(?:应用|應用|程序|程式|软件|軟體)名(?:称|稱)?(?:用(?:中文|英文|原文)|为|為|是)?[「“"]?{target}[」”"]?|'
            rf'(?:同一轮|同一輪|本轮|本輪)?(?:只|仅|僅)(?:输出|輸出)\s*open\s+["「]?{target}["」]?'
            rf"(?:\s*(?:和|与|與)\s*done)?(?:\s*[一两兩二12]行)?|"
            r"(?:then )?stop|nothing else",
            clause,
            re.I,
        ):
            return None
    return name
