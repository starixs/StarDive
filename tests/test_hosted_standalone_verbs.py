"""Idle voice turns that name a non-点 action verb and an explicit target start a task."""

import pytest

from freefall.live.hosted_tasks import standalone_request


@pytest.mark.parametrize(
    "text",
    [
        "右击桌面",
        "右击保存按钮",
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
        "帮我右击桌面",
        "请拖拽滑块",
        "然后启动设置",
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
        # Short directions and arrow-key names are a whole target.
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
    ],
)
def test_non_dian_action_verbs_open_a_standalone_request(text):
    assert standalone_request(text, scoped=True)


@pytest.mark.parametrize(
    "text",
    [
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
    ],
)
def test_fragments_with_non_dian_verbs_stay_out_of_a_new_task(text):
    assert not standalone_request(text, scoped=False)
    assert not standalone_request(text, scoped=True)


@pytest.mark.parametrize(
    "text",
    [
        "展开类别列表",
        "收起类别列表",
        "请展开「类别」面板",
        "请收起“类别列表”",
        "查看类别",
        "圈出类别标题",
        "选中类别标签",
        "点击类别按钮",
        "请帮我展开类别选项卡",
    ],
)
def test_complete_category_control_request_keeps_its_noun(text):
    assert standalone_request(text, scoped=True)


@pytest.mark.parametrize(
    "text",
    [
        "类别里别点",
        "分类别动",
        "不要展开类别",
        "类别不对",
        "别展开类别列表",
        "暂时别收起类别面板",
        "展开分类别动",
        "请展开类别列表，别点其他地方",
        "取消展开类别",
        "不对，收起类别列表",
        "展开类别并收起分类列表",
        "展开类别列表吗？",
        "展开类别列表没反应",
        "点击类别里的第二个",
        "展开别的列表",
    ],
)
def test_incomplete_negative_or_compound_category_request_stays_out(text):
    assert not standalone_request(text, scoped=True)
