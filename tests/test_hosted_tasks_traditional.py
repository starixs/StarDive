"""Traditional Chinese requests in the hosted Live task loop.

`interaction`, `explicit_switch` and `standalone_request` in
`freefall.live.hosted_tasks` only knew simplified Chinese, so a Traditional
speaker asking for progress or switching to a named target was handed to the
planner as a new task, and an idle standalone command such as `點擊儲存` was
answered with `needs_clarification`.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from freefall.live.hosted_tasks import explicit_switch, interaction, standalone_request
from test_hosted_tasks import hosted, request, result

PROGRESS_PAIRS = (
    ("现在做到哪了？", "現在做到哪了？"),
    ("请问做到哪里了", "請問做到哪裡了"),
    ("告诉我进展如何", "告訴我進展如何"),
    ("进度怎么样了", "進度怎麼樣了"),
    ("进度如何", "進度如何"),
    ("完成了吗", "完成了嗎"),
    ("做完了吗", "做完了嗎"),
)

CLARIFY_PAIRS = (
    ("不是这个，是旁边那个。", "不是這個，是旁邊那個。"),
    ("打开刚才那个文件夹。", "打開剛才那個文件夾。"),
    ("切换到刚才那个文件夹", "切換到剛才那個資料夾"),
    ("切换到另一个窗口", "切換到另一個視窗"),
)

SWITCH_PAIRS = (
    ("请停止", "請停止"),
    ("别做了", "別做了"),
    ("换成微信", "換成微信"),
    ("改为搜索", "改為搜尋"),
    ("请帮我取消", "請幫我取消"),
    ("停下来", "停下來"),
)

STANDALONE_PAIRS = (
    ("打开设置", "打開設定"),
    ("进入设置", "進入設定"),
    ("双击保存", "雙擊儲存"),
    ("点击保存", "點擊儲存"),
    ("点一下保存", "點一下儲存"),
    ("搜索设置", "搜尋設定"),
    ("切换到设置", "切換到設定"),
    ("输入文字", "輸入文字"),
    ("填写内容", "填寫內容"),
    ("发送消息", "發送訊息"),
    ("滚动页面", "滾動頁面"),
    ("选择文件", "選擇檔案"),
    ("关闭窗口", "關閉視窗"),
    ("删除文件", "刪除檔案"),
    ("保存草稿", "儲存草稿"),
    ("导出报告", "匯出報告"),
    ("复制链接", "複製連結"),
    ("撤销操作", "撤銷操作"),
)

STANDALONE_GUARDS = (
    "点击",
    "點擊",
    "点一下",
    "點一下",
    "点开",
    "點開",
    "按下",
    "切换到",
    "切換到",
    "点哪个？",
    "點哪個？",
    "点哪个",
    "點哪個",
    "右击哪个",
    "右擊哪個",
    "在列表里点它",
    "在列表裡點它",
    "继续上一次",
    "繼續上一次",
    "在对话框不要点保存",
    "在對話框不要點保存",
    "在列表里点哪个？",
    "在列表裡點哪個？",
    "在对话框输入",
    "在對話框輸入",
    "导出报告失败",
    "匯出報告失敗",
    "删除失败",
    "刪除失敗",
)


@pytest.mark.parametrize("simplified,traditional", PROGRESS_PAIRS)
def test_traditional_progress_questions_stay_progress(simplified, traditional):
    for text in (simplified, traditional):
        assert interaction(text) == "progress"


@pytest.mark.parametrize("simplified,traditional", CLARIFY_PAIRS)
def test_traditional_unresolved_references_stay_clarify_target(simplified, traditional):
    for text in (simplified, traditional):
        assert interaction(text) == "clarify_target"


@pytest.mark.parametrize("simplified,traditional", SWITCH_PAIRS)
def test_traditional_explicit_switches_stop_the_old_plan(simplified, traditional):
    for text in (simplified, traditional):
        assert explicit_switch(text)


@pytest.mark.parametrize("simplified,traditional", STANDALONE_PAIRS)
def test_traditional_standalone_requests_open_a_new_task(simplified, traditional):
    for text in (simplified, traditional):
        assert standalone_request(text, scoped=True)
        assert standalone_request(text)


@pytest.mark.parametrize("text", STANDALONE_GUARDS)
def test_traditional_fragments_questions_and_failures_stay_unaccepted(text):
    assert not standalone_request(text, scoped=True)


@pytest.mark.parametrize(
    "words,expected",
    [
        ("請問做到哪裡了？", "progress"),
        ("告訴我進展如何。", "progress"),
        ("切換到剛才那個資料夾。", "clarify_target"),
        ("不是這個，是旁邊那個。", "clarify_target"),
    ],
)
def test_traditional_voice_interaction_does_not_cancel_the_job(monkeypatch, words, expected):
    async def run():
        async with hosted(monkeypatch) as (s, peer, events):
            s.current = s.tasks.add("原始任務", activate=True).id
            old = s.job = asyncio.create_task(asyncio.Event().wait())
            monkeypatch.setattr(s, "start", AsyncMock(return_value={"task_id": 7}))
            request(peer, words, op="start")
            response = await result(peer)
            assert response.get("error") == expected
            assert not old.done()
            s.start.assert_not_called()
            assert any(k in ("say", "error") for k, _ in events)
            assert not s.live.holding_input()

    asyncio.run(run())


@pytest.mark.parametrize("words", ["點擊儲存", "打開設定", "刪除檔案"])
def test_traditional_idle_standalone_request_reaches_the_planner(monkeypatch, words):
    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            start = AsyncMock(return_value={"task_id": 9})
            monkeypatch.setattr(s, "start", start)
            request(peer, words, op="supplement")
            response = await result(peer)
            assert response.get("ok")
            assert start.await_args.args[0] == words

    asyncio.run(run())


@pytest.mark.parametrize("words", ["點擊", "點一下", "在對話框不要點保存", "匯出報告失敗"])
def test_traditional_fragment_while_idle_stays_a_clarification(monkeypatch, words):
    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            monkeypatch.setattr(s, "start", AsyncMock())
            request(peer, words, op="supplement")
            response = await result(peer)
            assert response.get("error") == "needs_clarification"
            s.start.assert_not_awaited()

    asyncio.run(run())
