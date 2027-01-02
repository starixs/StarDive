"""Traditional Chinese instant commands: same fast path as Simplified.

Pure string grammar only: no network, model, screen or real input.
"""

import pytest

from freefall import instant

# A scroll five seconds ago makes the repeat commands ("again", "a little
# more") valid; the other commands ignore these keywords.
MATCH_KW = dict(platform="macos", app="Safari", last_scroll=(100.0, 0, 360), now=105.0)

# (Simplified, Traditional) for every Mandarin instant command in the map.
# Some wording is identical in both scripts; those pairs guard the shared map.
ZH_COMMAND_PAIRS = [
    # Scroll
    ("向下滚动", "向下滾動"),
    ("往下滚动", "往下滾動"),
    ("向下滚", "向下滾"),
    ("往下滚", "往下滾"),
    ("向下滑", "向下滑"),
    ("往下滑", "往下滑"),
    ("下滑", "下滑"),
    ("滑下去", "滑下去"),
    ("往下翻", "往下翻"),
    ("向下翻", "向下翻"),
    ("往下拉", "往下拉"),
    ("向下拉", "向下拉"),
    ("向上滚动", "向上滾動"),
    ("往上滚动", "往上滾動"),
    ("向上滚", "向上滾"),
    ("往上滚", "往上滾"),
    ("向上滑", "向上滑"),
    ("往上滑", "往上滑"),
    ("上滑", "上滑"),
    ("滑上去", "滑上去"),
    ("往上翻", "往上翻"),
    ("向上翻", "向上翻"),
    ("往上拉", "往上拉"),
    ("向上拉", "向上拉"),
    ("往下滑一点", "往下滑一點"),
    ("往下滚一点", "往下滾一點"),
    ("向下滑一点", "向下滑一點"),
    ("往下翻一点", "往下翻一點"),
    ("往上滑一点", "往上滑一點"),
    ("往上滚一点", "往上滾一點"),
    ("向上滑一点", "向上滑一點"),
    ("往上翻一点", "往上翻一點"),
    ("往下多滑一点", "往下多滑一點"),
    ("往下多滚一点", "往下多滾一點"),
    ("往下多翻一点", "往下多翻一點"),
    ("往上多滑一点", "往上多滑一點"),
    ("往上多滚一点", "往上多滾一點"),
    ("往上多翻一点", "往上多翻一點"),
    # Page scroll
    ("向下翻页", "向下翻頁"),
    ("往下翻页", "往下翻頁"),
    ("往下翻一页", "往下翻一頁"),
    ("向下翻一页", "向下翻一頁"),
    ("翻下一页", "翻下一頁"),
    ("下一页", "下一頁"),
    ("向上翻页", "向上翻頁"),
    ("往上翻页", "往上翻頁"),
    ("往上翻一页", "往上翻一頁"),
    ("向上翻一页", "向上翻一頁"),
    ("翻上一页", "翻上一頁"),
    ("上一页", "上一頁"),
    ("往下翻半页", "往下翻半頁"),
    ("向下翻半页", "向下翻半頁"),
    ("翻半页", "翻半頁"),
    ("往上翻半页", "往上翻半頁"),
    ("向上翻半页", "向上翻半頁"),
    # Repeat scroll
    ("再滑一下", "再滑一下"),
    ("再滚一下", "再滾一下"),
    ("再翻一下", "再翻一下"),
    ("继续滑", "繼續滑"),
    ("继续滚", "繼續滾"),
    ("继续翻", "繼續翻"),
    ("再来一次", "再來一次"),
    ("再滑一点", "再滑一點"),
    ("再滚一点", "再滾一點"),
    ("再翻一点", "再翻一點"),
    ("稍微再滑一点", "稍微再滑一點"),
    # Tabs & zoom
    ("下一个标签页", "下一個標籤頁"),
    ("下一个标签", "下一個標籤"),
    ("下个标签页", "下個標籤頁"),
    ("下个标签", "下個標籤"),
    ("切到下一个标签页", "切到下一個標籤頁"),
    ("切到下一个标签", "切到下一個標籤"),
    ("上一个标签页", "上一個標籤頁"),
    ("上一个标签", "上一個標籤"),
    ("上个标签页", "上個標籤頁"),
    ("上个标签", "上個標籤"),
    ("切到上一个标签页", "切到上一個標籤頁"),
    ("切到上一个标签", "切到上一個標籤"),
    ("新建标签页", "新建標籤頁"),
    ("新建标签", "新建標籤"),
    ("开个新标签", "開個新標籤"),
    ("打开新标签页", "打開新標籤頁"),
    ("新标签页", "新標籤頁"),
    ("放大", "放大"),
    ("放大一点", "放大一點"),
    ("放大页面", "放大頁面"),
    ("缩小", "縮小"),
    ("缩小一点", "縮小一點"),
    ("缩小页面", "縮小頁面"),
    # Browser nav, find & undo
    ("在本页查找", "在本頁查找"),
    ("页内查找", "頁內查找"),
    ("页面查找", "頁面查找"),
    ("查找本页", "查找本頁"),
    ("搜索本页", "搜尋本頁"),
    ("刷新页面", "刷新頁面"),
    ("刷新", "刷新"),
    ("刷新一下", "刷新一下"),
    ("重新加载", "重新載入"),
    ("重新加载页面", "重新載入頁面"),
    ("后退", "後退"),
    ("返回上一页", "返回上一頁"),
    ("退回上一页", "退回上一頁"),
    ("前进", "前進"),
    ("前进一页", "前進一頁"),
    ("撤销", "撤銷"),
    ("撤回", "撤回"),
    ("撤销一下", "撤銷一下"),
    # Pointer clicks
    ("点一下", "點一下"),
    ("单击", "單擊"),
    ("点这里", "點這裡"),
    ("点击这里", "點擊這裡"),
    ("双击", "雙擊"),
    ("双击这里", "雙擊這裡"),
    ("点两下", "點兩下"),
    ("右键", "右鍵"),
    ("右键点击", "右鍵點擊"),
    ("右键这里", "右鍵這裡"),
    ("点右键", "點右鍵"),
]


@pytest.mark.parametrize("simp, trad", ZH_COMMAND_PAIRS)
def test_traditional_command_matches_simplified(simp, trad):
    expected = instant.match(simp, **MATCH_KW)
    assert expected is not None
    assert instant.match(trad, **MATCH_KW) == expected


@pytest.mark.parametrize(
    "text, kind, extra",
    [
        ("向下捲動", "scroll", dict(dy=360)),
        ("往上捲動", "scroll", dict(dy=-360)),
        ("下一頁", "scroll", dict(pages=1.0)),
        ("上一頁", "scroll", dict(pages=-1.0)),
        ("重新整理", "press", dict(keys=("cmd", "r"))),
        ("重新整理頁面", "press", dict(keys=("cmd", "r"))),
        ("搜尋本頁", "press", dict(keys=("cmd", "f"))),
        ("點擊這裡", "click", {}),
        ("雙擊這裡", "click", dict(count=2)),
        ("右鍵點擊", "click", dict(button="right")),
        # Common zh-TW wording for tabs and scrolling.
        ("開新分頁", "press", dict(keys=("cmd", "t"))),
        ("新分頁", "press", dict(keys=("cmd", "t"))),
        ("切換到下一個分頁", "press", dict(keys=("control", "tab"))),
        ("上一個分頁", "press", dict(keys=("control", "shift", "tab"))),
        ("繼續捲", "repeat", dict(dy=360)),
    ],
)
def test_traditional_commands_produce_the_same_intent(text, kind, extra):
    assert instant.match(text, **MATCH_KW) == instant.Intent(kind, **extra)


@pytest.mark.parametrize(
    "prefix",
    ["請", "請你", "請您", "麻煩", "麻煩你", "麻煩您", "幫我", "請幫我", "請你幫我", "麻煩你幫我", "你幫我", "您幫我"],
)
@pytest.mark.parametrize(
    "base, kind, extra",
    [
        ("重新整理", "press", dict(keys=("cmd", "r"))),
        ("點擊這裡", "click", {}),
        ("向下捲動", "scroll", dict(dy=360)),
        ("向上翻一頁", "scroll", dict(pages=-1.0)),
        ("縮小", "press", dict(keys=("cmd", "-"))),
        ("開新分頁", "press", dict(keys=("cmd", "t"))),
        ("後退", "press", dict(keys=("cmd", "["))),
        ("撤銷", "press", dict(keys=("cmd", "z"))),
        ("打開系統設定", "open", dict(text="系統設定")),
    ],
)
def test_traditional_polite_prefixes_keep_the_instant_command(prefix, base, kind, extra):
    assert instant.match(prefix + base, platform="macos", app="Safari") == instant.Intent(kind, **extra)


@pytest.mark.parametrize(
    "text, name",
    [
        ("打開計算機", "計算機"),
        ("開啟備忘錄", "備忘錄"),
        ("啟動終端機", "終端機"),
        ("切換到系統設定", "系統設定"),
        ("請幫我打開備忘錄", "備忘錄"),
        ("打開系統設定應用程式", "系統設定"),
        ("打開系統設定應用", "系統設定"),
        ("打開系統設定軟體", "系統設定"),
        ("打開系統設定程式", "系統設定"),
        ("打開“備忘錄”", "備忘錄"),
    ],
)
def test_traditional_open_requests(text, name):
    assert instant.match(text, platform="macos") == instant.Intent("open", text=name)


def test_traditional_open_and_polite_guards():
    # Long tasks, unknown bare names and anaphora still go to the model.
    # Browser/preset-browser/Finder aliases are not resolvable by the macOS/Windows open
    # tables yet, so they must fall through to the model instead of failing fast-lane.
    assert instant.match("打開瀏覽器", platform="macos") is None
    assert instant.match("打開預設瀏覽器", platform="macos") is None
    assert instant.match("打開尋找器", platform="macos") is None
    assert instant.match("打開系統設定然後點擊確認", platform="macos") is None
    assert instant.match("打開系統設定並且輸入文字", platform="macos") is None
    assert instant.match("打開設定", platform="macos") is None
    assert instant.match("打開這個", platform="macos") is None
    assert instant.match("打開系統設定裡的顯示器", platform="macos") is None
    assert instant.match("請幫我打開設定", platform="macos") is None
    # Bare 請/麻煩 are not commands and bare 你 is not a polite prefix.
    assert instant.match("請", platform="macos") is None
    assert instant.match("麻煩你", platform="macos") is None
    assert instant.match("你重新整理", platform="macos", app="Safari") is None
    # Browser scope is unchanged for Traditional reload/find/tab.
    assert instant.match("重新整理", platform="macos", app="notepad") is None
    assert instant.match("搜尋本頁", platform="macos", app="notepad") is None
    assert instant.match("開新分頁", platform="macos", app="notepad") is None
    assert instant.match("重新整理", platform="windows", app="msedge.exe").keys == ("control", "r")
    assert instant.match("向下捲動然後點擊確認", platform="macos") is None
    # Simplified behavior stays intact.
    assert instant.match("请帮我刷新页面", platform="macos", app="Safari").keys == ("cmd", "r")
    assert instant.match("打开系统设置", platform="macos") == instant.Intent("open", text="系统设置")
    assert instant.match("向下滚动然后点击确认", platform="macos") is None


def test_traditional_strip_polite_prefix_and_platform_keys():
    assert instant.strip_polite_prefix("請幫我向下捲動") == "向下捲動"
    assert instant.strip_polite_prefix("麻煩你開新分頁。") == "開新分頁"
    assert instant.match("請幫我縮小", platform="windows").keys == ("control", "-")
    assert instant.match("請幫我縮小", platform="macos").keys == ("cmd", "-")


def test_traditional_pagination_guard_keeps_fast_lane_browser_only():
    from freefall.stardive.fast_lane import match_fast_lane

    now = 100.0
    cases = (("下一頁", 1), ("上一頁", -1), ("下一页", 1), ("上一页", -1))
    for phrase, direction in cases:
        # Outside a browser the page key is ambiguous and must fall through to the model.
        intent, _ = match_fast_lane(phrase, mode="drive", platform="macos", app="Notes", last_scroll=None, now=now)
        assert intent is None
        # Inside a browser both scripts keep the fast-lane page shortcut.
        intent, _ = match_fast_lane(phrase, mode="drive", platform="macos", app="Safari", last_scroll=None, now=now)
        assert intent is not None and intent.kind == "scroll"
        assert intent.pages == float(direction)
