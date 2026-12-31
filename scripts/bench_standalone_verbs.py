"""Measure Chinese and English standalone requests that start with a non-点 action verb."""

from __future__ import annotations

import argparse
import json

from freefall.live.hosted_tasks import standalone_request

if __package__:
    from .benchmark_controls import request_status
else:
    from benchmark_controls import request_status

# Spoken requests that name an explicit target and should open a task when idle.
REQUESTS = (
    # Existing click forms, kept as guards.
    "点击保存",
    "点保存",
    "点一下保存",
    "点一下发送按钮",
    "点开设置",
    "轻点保存",
    "点发送",
    "点蓝色保存按钮",
    "帮我点保存按钮",
    "帮我点一下发送",
    "请点保存",
    "再点一下保存",
    "然后点保存",
    "在对话框点一下保存",
    "在搜索框里点搜索",
    "单击保存",
    "双击保存",
    "按下回车",
    "按保存",
    "选择保存",
    # Other Chinese action verbs with an explicit target.
    "右击桌面",
    "右击保存按钮",
    "请拖拽滑块",
    "然后启动设置",
    "帮我右击桌面",
    "拖动窗口",
    "拖拽滑块",
    "在窗口拖动滑块",
    "启动设置",
    "关掉窗口",
    "导出文件",
    "选中保存",
    "圈出保存",
    "框选区域",
    "收起侧边栏",
    "展开菜单",
    "返回上一页",
    "撤销修改",
    "剪切这段文字",
    "保存文件",
    "删除临时文件",
    "删掉旧文件",
    "提交表单",
    "导出失败记录",
    "删除失败的文件",
    # English requests for the same verbs.
    "right-click Save",
    "drag the slider",
    "launch Safari",
    "switch to Finder",
    "fill the form",
    "fill in the form",
    "please fill in the form",
    "save the file",
    "delete the temp file",
    "export the list",
    "refresh the page",
    "please right-click the icon",
    # Short scroll directions and arrow-key names are whole targets.
    "scroll down",
    "scroll up",
    "please scroll down",
    "scroll down one page",
    "press Up",
    "press Down",
    "press enter",
    "scroll to top",
    "输入in",
    "type in the box",
)

# Fragments, questions and negations that must stay out of a new task.
FRAGMENTS = (
    # Existing fragments, kept as guards.
    "点",
    "点一下",
    "点哪个？",
    "在列表里点它",
    "在对话框不要点保存",
    "刚才点了保存吗",
    "继续点保存",
    "我点了一个外卖",
    "这个按钮点了没反应",
    "有没有点过保存",
    "打开",
    "从菜单打开",
    # New verbs without a usable target or with anaphoric/negated wording.
    "右击",
    "拖动",
    "拖拽",
    "启动",
    "关掉",
    "导出",
    "选中",
    "圈出",
    "框选",
    "收起",
    "展开",
    "返回",
    "撤销",
    "剪切",
    "保存",
    "删除",
    "删掉",
    "提交",
    "right-click",
    "drag",
    "launch",
    "switch to",
    "refresh",
    "拖动一下",
    "拖动它",
    "在列表里右击它",
    "继续拖动保存",
    "刚才右击过保存",
    "右击哪个？",
    "在对话框不要拖动滑块",
    "我拖动了一个窗口",
    "这个按钮拖动没反应",
    "right-click it",
    "fill in",
    "please fill in",
    "右击哪个",
    "右击桌面没反应",
    "导出报告失败",
    "save failed",
    "right-click doesn't work",
    # A dangling particle after an English verb has no target yet.
    "click in",
    "type in",
    "fill in on",
    "fill in in",
    "switch to to",
    "scroll to",
)


def run() -> dict:
    requests = [dict(text=text, accepted=standalone_request(text, scoped=True)) for text in REQUESTS]
    fragments = [dict(text=text, accepted=standalone_request(text, scoped=True)) for text in FRAGMENTS]
    return dict(
        summary=dict(
            requests_accepted=sum(row["accepted"] for row in requests),
            requests_total=len(requests),
            fragments_accepted=sum(row["accepted"] for row in fragments),
            fragments_total=len(fragments),
        ),
        requests=requests,
        fragments=fragments,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    data = run()
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return request_status(data, REQUESTS, FRAGMENTS)


if __name__ == "__main__":
    raise SystemExit(main())
