from freefall.commands import Command, LineParser, Rejected, parse_all, parse_line


def cmd(line, **kw):
    p = parse_line(line, **kw)
    assert isinstance(p, Command), p
    return p


def test_numeric_bounds():
    for prefix in ("wait ", "click 0 0 x", "task activate ", "scroll 0 0 0 "):
        assert isinstance(parse_line(prefix + "9" * 5000), Rejected)
    assert cmd("move 2.5 3.5").args == {"x": 2, "y": 4}


def test_cut_off_quoted_text_is_rejected():
    for line in ('type "rm -rf ~/Doc', 'say "half', "type 'x", 'type "', 'done "all good', 'task add "x'):
        p = parse_line(line)
        assert isinstance(p, Rejected) and "unterminated" in p.reason, line
    assert cmd(r'type "say \"hi\""').args == {"text": 'say "hi"'}
    assert cmd("say 'it's fine'").args == {"text": "it's fine"}
    assert cmd("say don't stop").args == {"text": "don't stop"}


def test_basic_verbs():
    assert cmd("move 10 20").args == {"x": 10, "y": 20}
    assert cmd("click 5 6").args == {"x": 5, "y": 6, "button": "left", "count": 1}
    assert cmd("click 5 6 right x2").args == {"x": 5, "y": 6, "button": "right", "count": 2}
    assert cmd("double 1 2").verb == "double"
    assert cmd("drag 1 2 3 4").args == {"x1": 1, "y1": 2, "x2": 3, "y2": 4}
    assert cmd("scroll 100 200 0 300").args == {"x": 100, "y": 200, "dx": 0, "dy": 300}
    assert cmd('type "hello world"').args == {"text": "hello world"}
    assert cmd("press cmd+shift+t").args == {"keys": ["cmd", "shift", "t"]}
    assert cmd("press Enter").args == {"keys": ["return"]}
    assert cmd("hold shift").args == {"key": "shift", "modifier": True}
    assert cmd("release shift").args["key"] == "shift"
    assert cmd("wait 250").args == {"ms": 250}
    assert cmd("inspect 1 2 30 40").args == {"x": 1, "y": 2, "w": 30, "h": 40}
    assert cmd('say "on it"').args == {"text": "on it"}
    assert cmd('done "searched"').args == {"text": "searched"}
    assert cmd('note "remember"').args == {"text": "remember"}
    assert cmd('task add "buy milk"').args == {"op": "add", "text": "buy milk"}
    assert cmd("task activate 3").args == {"op": "activate", "id": 3}
    assert cmd("task done 3").args == {"op": "done", "id": 3}


def test_lenient_forms():
    assert cmd("- click 10, 20").args["x"] == 10
    assert cmd("1. click(10, 20)").args["y"] == 20
    assert cmd("`press cmd+l`").args["keys"] == ["cmd", "l"]
    assert cmd("click 10.6 20.2").args == {"x": 11, "y": 20, "button": "left", "count": 1}
    assert cmd("type “smart quotes”").args["text"] == "smart quotes"
    assert (
        cmd('answer "已在必应学术搜索“核废水 论文”，结果如下"').args["text"]
        == "已在必应学术搜索“核废水 论文”，结果如下"
    )
    assert cmd('box 10 20 100 50 "点击“确认”按钮" color=red').args["label"] == "点击“确认”按钮"
    assert cmd('done "已完成“核废水”检索"').args["text"] == "已完成“核废水”检索"
    assert cmd("answer “已在必应学术搜索“核废水 论文””").args["text"] == "已在必应学术搜索“核废水 论文”"
    assert cmd('type "line\\nbreak \\"q\\""').args["text"] == 'line\nbreak "q"'
    assert cmd("press cmd + l").args["keys"] == ["cmd", "l"]
    assert cmd("hotkey cmd+t").verb == "press"
    assert cmd("doubleclick 3 4").verb == "double"


def test_prose_is_ignored():
    assert parse_line("I will open the browser now.") is None
    assert parse_line("Move the mouse to the search box") is None
    assert parse_line("Type the query into the box") is None
    assert parse_line("") is None
    assert parse_line("# comment") is None


def test_rejections():
    assert isinstance(parse_line("click 10"), Rejected)
    assert isinstance(parse_line("press cmd+notakey"), Rejected)
    assert isinstance(parse_line("wait 999999"), Rejected)
    assert isinstance(parse_line("click 2000 10", width=1280, height=800), Rejected)
    assert isinstance(parse_line("click 1 2 sideways"), Rejected)
    assert isinstance(parse_line("task activate abc"), Rejected)
    assert isinstance(parse_line('type ""'), Rejected)


def test_incremental_parser_emits_only_complete_lines():
    p = LineParser(width=1280, height=800)
    assert p.feed("click 1") == []
    assert p.feed("0 20\npre") and p.buffer == "pre"
    out = p.feed('ss return\ntype "a')
    assert [c.verb for c in out] == ["press"]
    out = p.feed('b"\n')
    assert out[0].args["text"] == "ab"
    assert p.flush() == []


def test_code_fences_and_flush():
    text = '```\nclick 1 2\npress return\n```\ndone "ok"'
    out = parse_all(text)
    assert [c.verb for c in out] == ["click", "press", "done"]
    assert [c.index for c in out] == [0, 1, 2]


def test_complete_bracketed_pointer_options_match_the_unwrapped_line():
    for line, plain in (
        ("click 72 19 [left]", "click 72 19 left"),
        ("click 72 19 [Right] [x2]", "click 72 19 Right x2"),
        ("click 72 19 [middle][x3]", "click 72 19 middle x3"),
        ("click(72, 19, [x1])", "click 72, 19, x1"),
        ("click 72 19 [ left ] x2", "click 72 19 left x2"),
        ("click 72 19 right [X2]", "click 72 19 right X2"),
        ("click 72 19 [x3]", "click 72 19 x3"),
    ):
        assert cmd(line) == cmd(plain)
    assert isinstance(parse_line("click 72 19 [left]", width=72, height=20), Rejected)
    assert isinstance(parse_line("click #4 [left]", elements={4: {"role": "button"}}), Rejected)
    plan = parse_all("click 250 500 [right][x2]\nwait 25\n", width=800, height=600, space="norm1000")
    assert [item.raw for item in plan] == ["click 200 300 right x2", "wait 25"]
    assert cmd('type "click 72 19 [right]"').args["text"] == "click 72 19 [right]"
    assert cmd("say “hold mouse [left]”").args["text"] == "hold mouse [left]"


def test_bracketed_click_options_do_not_hide_conflicts_or_trailing_text():
    for line in (
        "click 72 19 [left|right|middle]",
        "click 72 19 [xN]",
        "click 72 19 [x4]",
        "click １２ ２１ [left]",
        "click ٤٧ ١٢ [right]",
        "click 72 19 [rigth]",
        "click 72 19 [left][right]",
        "click 72 19 [x2] x3",
        "click 72 19 [x3][left]",
        "click 72 19 [left]over",
        "click 72 19 [right]x2",
        "click 72 19 [left] typo",
        'click 72 19 "[left]"',
        "rightclick 72 19 [left]",
        "click 72 19 [left] [left]",
        "click 72 19 [x2] [x2]",
        "click 72 19 left [middle]",
        "click 72 19 [right] [extra]",
    ):
        assert isinstance(parse_line(line), Rejected), line
