"""Traditional Chinese activation boundaries for Windows Drive."""

import pytest

from freefall.server.windows_outcome import activation_goal, relative_target


@pytest.mark.parametrize(
    ("task", "expected"),
    [
        ("請只啟動系統自帶的畫圖，打開後立即結束，不要點擊或輸入。", "畫圖"),
        ("請啟動應用「試驗台」，應用名稱用中文「試驗台」。保持它在前台，打開成功就結束。", "試驗台"),
        ("把編輯器調到前台", "編輯器"),
        ("將編輯器調到前台", "編輯器"),
        ("請開啟系統自帶的計算機，開啟後立即結束。", "計算機"),
        ("請打開畫圖，只輸出 open 畫圖 和 done 一行。", "畫圖"),
        ("請切換到畫圖，切換成功就返回。", "畫圖"),
        ("請把「畫圖」切換到前台", "畫圖"),
        # 程式 as an app-noun prefix is recognized like 應用程式 / 應用 / 軟體.
        ("打開程式 計算機", "計算機"),
        ("開啟程式 記事本", "記事本"),
        ("請啟動程式 畫圖，啟動成功就結束。", "畫圖"),
        # Simplified and English activation requests keep their existing behavior.
        ("请只启动系统自带的画图，打开后立即结束，不要点击或输入。", "画图"),
        ("请启动应用「试验台」，应用名用中文「试验台」。保持它在前台，打开成功就结束。", "试验台"),
        ("把编辑器调到前台", "编辑器"),
        ("Please launch Test Tool.", "Test Tool"),
    ],
)
def test_traditional_only_activation(task, expected):
    assert activation_goal(task) == expected


@pytest.mark.parametrize(
    "task",
    [
        "打開測試工具並輸入 abc",
        "打開測試工具，接著計算三加四",
        "打開測試工具後發送訊息",
        "打開測試工具後點擊儲存",
        "打開下載資料夾",
        "請打開第三個影片",
        "打開第 4 條結果",
        "打開右邊的卡片",
        "打開最後一個項目",
        "打開倒數第二個結果",
        "打開這個網頁",
        "請打開畫圖並輸入 abc",
        "打開畫圖後打開記事本",
        "打開畫圖，然後點擊儲存",
        "不要打開測試工具",
        "切到日曆，查看行程",
        # Simplified and English workflows stay multi-step.
        "打开测试工具并输入 abc",
        "打开下载文件夹",
        "请打开第三个视频",
        "打开第 4 条结果",
        "打开右边的卡片",
        "open Example and type hello",
        "open Example, then launch Other",
    ],
)
def test_traditional_workflows_are_not_terminal_on_activation(task):
    assert activation_goal(task) is None


@pytest.mark.parametrize(
    "name",
    [
        "第三個影片",
        "第 4 條結果",
        "第二項",
        "最左",
        "右邊的卡片",
        "當前頁",
        "列表裡",
        "頁面上",
        "倒數第二",
        "最後一項",
        "這一列",
        "那一行",
    ],
)
def test_traditional_relative_targets(name):
    assert relative_target(name)


@pytest.mark.parametrize("name", ["畫圖", "記事本", "計算機", "Test Tool"])
def test_traditional_literal_targets(name):
    assert not relative_target(name)
