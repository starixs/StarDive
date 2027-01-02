"""Traditional Chinese in the live AX resolver. No real windows."""

import pytest

from freefall.live import match_ax


def el(role, title, x, y, w=80, h=24):
    return dict(role=role, title=title, x=x, y=y, w=w, h=h)


def picked(target, candidates):
    result = match_ax(target, candidates)
    return None if result is None else (result[0]["role"], result[0]["title"])


ROLE_PAIRS = (
    (
        "点击搜索输入框",
        "請點擊搜尋輸入框",
        [el("AXTextField", "搜索", 10, 10), el("AXButton", "搜索", 300, 10)],
        [el("AXTextField", "搜尋", 10, 10), el("AXButton", "搜尋", 300, 10)],
        "AXTextField",
    ),
    (
        "点击搜索按钮",
        "點擊搜尋按鈕",
        [el("AXTextField", "搜索", 10, 10), el("AXButton", "搜索", 300, 10)],
        [el("AXTextField", "搜尋", 10, 10), el("AXButton", "搜尋", 300, 10)],
        "AXButton",
    ),
    (
        "点击下载按钮",
        "點擊下載按鈕",
        [el("AXLink", "取消下载", 0, 0), el("AXButton", "下载", 300, 0)],
        [el("AXLink", "取消下載", 0, 0), el("AXButton", "下載", 300, 0)],
        "AXButton",
    ),
    (
        "点击同意复选框",
        "點擊同意核取方塊",
        [el("AXButton", "同意", 0, 0), el("AXCheckBox", "同意", 300, 0)],
        [el("AXButton", "同意", 0, 0), el("AXCheckBox", "同意", 300, 0)],
        "AXCheckBox",
    ),
    (
        "点击设置标签页",
        "點擊設定標籤頁",
        [el("AXButton", "设置", 0, 0), el("AXTab", "设置", 300, 0)],
        [el("AXButton", "設定", 0, 0), el("AXTab", "設定", 300, 0)],
        "AXTab",
    ),
    (
        "点击说明链接",
        "點擊說明連結",
        [el("AXButton", "说明", 0, 0), el("AXLink", "说明", 300, 0)],
        [el("AXButton", "說明", 0, 0), el("AXLink", "說明", 300, 0)],
        "AXLink",
    ),
    (
        "点击选项单选框",
        "點擊選項單選框",
        [el("AXCheckBox", "选项", 0, 0), el("AXRadioButton", "选项", 300, 0)],
        [el("AXCheckBox", "選項", 0, 0), el("AXRadioButton", "選項", 300, 0)],
        "AXRadioButton",
    ),
    (
        "点击语言下拉框",
        "點擊語言下拉選單",
        [el("AXButton", "语言", 0, 0), el("AXPopUpButton", "语言", 300, 0)],
        [el("AXButton", "語言", 0, 0), el("AXPopUpButton", "語言", 300, 0)],
        "AXPopUpButton",
    ),
    (
        "点击新建菜单项",
        "點擊新增選單項目",
        [el("AXButton", "新建", 0, 0), el("AXMenuItem", "新建", 300, 0)],
        [el("AXButton", "新增", 0, 0), el("AXMenuItem", "新增", 300, 0)],
        "AXMenuItem",
    ),
    (
        "点击文件菜单",
        "點擊檔案選單",
        [el("AXButton", "文件", 0, 0), el("AXMenuButton", "文件", 300, 0)],
        [el("AXButton", "檔案", 0, 0), el("AXMenuButton", "檔案", 300, 0)],
        "AXMenuButton",
    ),
)


@pytest.mark.parametrize("simplified, traditional, simp_cands, trad_cands, role", ROLE_PAIRS)
def test_traditional_chinese_role_words_pick_the_spoken_control_type(
    simplified, traditional, simp_cands, trad_cands, role
):
    simplified_hit = match_ax(simplified, simp_cands)
    traditional_hit = match_ax(traditional, trad_cands)
    assert simplified_hit is not None and traditional_hit is not None
    assert simplified_hit[0]["role"] == role
    assert traditional_hit[0]["role"] == role
    assert traditional_hit[0]["title"] == simplified_hit[0]["title"].translate(
        str.maketrans("搜索下载设置说明选项语言新建文件", "搜尋下載設定說明選項語言新增檔案")
    )
    assert traditional_hit[1] == simplified_hit[1] == 1.0


def rows(title, count):
    return [el("AXButton", f"{title} {i}", 10, i * 30) for i in range(1, count + 1)]


ORDINAL_PAIRS = (
    ("第三个结果", "第三個結果", 6, 3),
    ("倒数第二个结果", "倒數第二個結果", 6, 5),
    ("最后一个结果", "最後一個結果", 6, 6),
    ("首个结果", "首個結果", 6, 1),
    ("点击第四个结果", "點擊第四個結果", 6, 4),
    ("第2个结果", "第2個結果", 6, 2),
    ("第十二个结果", "第十二個結果", 12, 12),
)


@pytest.mark.parametrize("simplified, traditional, count, number", ORDINAL_PAIRS)
def test_traditional_chinese_ordinals_resolve_the_same_row(simplified, traditional, count, number):
    simp_rows = rows("结果", count)[::-1]
    trad_rows = rows("結果", count)[::-1]
    simp_hit = match_ax(simplified, simp_rows)
    trad_hit = match_ax(traditional, trad_rows)
    assert simp_hit is not None and simp_hit[0]["title"] == f"结果 {number}"
    assert trad_hit is not None and trad_hit[0]["title"] == f"結果 {number}"
    assert trad_hit[1] == simp_hit[1]
    assert trad_hit[1] >= 0.65


def corners(title):
    return [
        el("AXButton", title, 0, 0),
        el("AXButton", title, 300, 0),
        el("AXButton", title, 10, 200),
        el("AXButton", title, 300, 200),
    ]


SPATIAL_PAIRS = (
    ("右下角的关闭按钮", "右下角的關閉按鈕", 300, 200),
    ("右上角的关闭按钮", "右上角的關閉按鈕", 300, 0),
    ("左下角的关闭按钮", "左下角的關閉按鈕", 10, 200),
    ("左上角的关闭按钮", "左上角的關閉按鈕", 0, 0),
    ("请点击右下角的关闭按钮", "請點擊右下角的關閉按鈕", 300, 200),
    ("点击这个右上角的关闭按钮", "點擊這個右上角的關閉按鈕", 300, 0),
)


@pytest.mark.parametrize("simplified, traditional, x, y", SPATIAL_PAIRS)
def test_traditional_chinese_spatial_qualifiers_pick_the_spoken_corner(simplified, traditional, x, y):
    simp_hit = match_ax(simplified, corners("关闭"))
    trad_hit = match_ax(traditional, corners("關閉"))
    assert simp_hit is not None and (simp_hit[0]["x"], simp_hit[0]["y"]) == (x, y)
    assert trad_hit is not None and (trad_hit[0]["x"], trad_hit[0]["y"]) == (x, y)
    assert trad_hit[1] == simp_hit[1] == 1.0


@pytest.mark.parametrize(
    "simplified, traditional, x, y",
    [("最右边的关闭按钮", "最右邊的關閉按鈕", 300, 0), ("最下面的关闭按钮", "最下面的關閉按鈕", 10, 200)],
)
def test_traditional_chinese_edge_qualifiers_pick_the_extreme_control(simplified, traditional, x, y):
    simp_cands = [el("AXButton", "关闭", 0, 0), el("AXButton", "关闭", 300, 0), el("AXButton", "关闭", 10, 200)]
    trad_cands = [el("AXButton", "關閉", 0, 0), el("AXButton", "關閉", 300, 0), el("AXButton", "關閉", 10, 200)]
    simp_hit = match_ax(simplified, simp_cands)
    trad_hit = match_ax(traditional, trad_cands)
    assert simp_hit is not None and (simp_hit[0]["x"], simp_hit[0]["y"]) == (x, y)
    assert trad_hit is not None and (trad_hit[0]["x"], trad_hit[0]["y"]) == (x, y)


@pytest.mark.parametrize(
    "simplified, traditional",
    [
        ("点击蓝色的保存按钮", "點擊藍色的儲存按鈕"),
        ("请帮我点击保存按钮", "請幫我點擊儲存按鈕"),
    ],
)
def test_traditional_chinese_button_qualifiers_still_match_the_visible_name(simplified, traditional):
    simp_cands = [el("AXButton", "取消保存", 0, 0), el("AXButton", "保存", 300, 0)]
    trad_cands = [el("AXButton", "取消儲存", 0, 0), el("AXButton", "儲存", 300, 0)]
    assert picked(simplified, simp_cands) == ("AXButton", "保存")
    assert picked(traditional, trad_cands) == ("AXButton", "儲存")


def test_press_prefix_is_reachable_before_single_char_press_verb():
    simp_cands = [el("AXButton", "取消保存", 0, 0), el("AXButton", "保存", 300, 0)]
    trad_cands = [el("AXButton", "取消儲存", 0, 0), el("AXButton", "儲存", 300, 0)]
    for target, cands, expected in (
        ("按下保存按钮", simp_cands, "保存"),
        ("按下儲存按鈕", trad_cands, "儲存"),
        ("按下確定按鈕", [el("AXButton", "取消確定", 0, 0), el("AXButton", "確定", 300, 0)], "確定"),
    ):
        hit = match_ax(target, cands)
        assert hit is not None and hit[0]["title"] == expected and hit[1] == 1.0


@pytest.mark.parametrize(
    "target, label",
    [("请假", "假"), ("請假", "假"), ("点餐", "餐"), ("點餐", "餐")],
)
def test_short_nouns_are_not_stripped_to_a_single_char_control(target, label):
    assert match_ax(target, [el("AXButton", label, 10, 10)]) is None
    assert match_ax(target, [el("AXButton", label, 10, 10), el("AXButton", "关闭", 20, 10)]) is None


def test_single_char_verb_noun_button_role_is_not_a_whole_label_shortcut():
    # 按键/按鍵 is a noun (or a bare role word), never a 1.0 whole-label hit on 键.
    hit = match_ax("按鍵", [el("AXButton", "鍵", 10, 10), el("AXButton", "關閉", 20, 10)])
    assert hit is None


def test_click_prefix_with_trailing_punctuation_keeps_the_whole_label():
    for target, names in (("點擊複製連結。", ("複製", "複製連結")), ("点击复制链接。", ("复制", "复制链接"))):
        cands = [el("AXMenuItem", name, 10, i * 50, 144, 28) for i, name in enumerate(names, 1)]
        hit = match_ax(target, cands)
        assert hit is not None and hit[0]["title"] == names[1] and hit[1] == 1.0


def test_traditional_chinese_action_word_is_not_treated_as_a_qualifier():
    assert match_ax("点击删除保存按钮", [el("AXButton", "保存", 300, 0)]) is None
    assert match_ax("點擊刪除儲存按鈕", [el("AXButton", "儲存", 300, 0)]) is None
    assert match_ax("点击保存按钮", [el("AXLink", "取消保存", 0, 0)]) is None
    assert match_ax("點擊儲存按鈕", [el("AXLink", "取消儲存", 0, 0)]) is None


@pytest.mark.parametrize(
    "target, names",
    [
        ("點擊複製連結", ("複製", "複製連結")),
        ("点击复制链接", ("复制", "复制链接")),
        ("複製連結", ("複製", "複製連結")),
    ],
)
def test_click_prefix_keeps_the_whole_visible_label_before_a_role_suffix(target, names):
    cands = [el("AXMenuItem", name, 10, i * 50, 144, 28) for i, name in enumerate(names, 1)]
    for ordered in (cands, cands[::-1]):
        hit = match_ax(target, ordered)
        assert hit is not None and hit[0]["title"] == names[1] and hit[1] == 1.0


def test_click_prefix_keeps_a_shared_visible_label_ambiguous():
    cands = [
        el("AXMenuItem", "複製連結", 10, 50, 144, 28),
        el("AXLink", "複製連結", 10, 100, 144, 28),
    ]
    assert match_ax("點擊複製連結", cands) is None
    # An explicit role still narrows the tie to the spoken control type.
    hit = match_ax("點擊複製連結按鈕", [el("AXTextField", "複製連結", 10, 10), el("AXButton", "複製連結", 10, 60)])
    assert hit is not None and hit[0]["role"] == "AXButton"


def test_traditional_chinese_guards_stay_ambiguous_or_missing():
    assert match_ax("第五个结果", rows("结果", 2)) is None
    assert match_ax("第五個結果", rows("結果", 2)) is None
    assert match_ax("最右边的关闭按钮", corners("关闭")) is None
    assert match_ax("最右邊的關閉按鈕", corners("關閉")) is None
    pair_s = [el("AXTextField", "搜索", 10, 10), el("AXButton", "搜索", 300, 10)]
    pair_t = [el("AXTextField", "搜尋", 10, 10), el("AXButton", "搜尋", 300, 10)]
    assert match_ax("点击搜索", pair_s) is None
    assert match_ax("點擊搜尋", pair_t) is None
