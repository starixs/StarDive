"""Tests for zero-overhead silent `think` cognitive channel in DSLStreamParser."""

from __future__ import annotations

import asyncio
import json
import time

from freefall.stardive.dsl import (
    STREAMABLE_TEXT_VERBS,
    VERBS,
    DSLStreamParser,
    extract_multiline_terminal_text,
    parse_dsl_line,
    parse_think_line,
    plain_reply,
    strip_think_lines,
)


def test_think_is_not_an_executable_or_streamable_verb() -> None:
    assert "think" not in VERBS
    assert "think" not in STREAMABLE_TEXT_VERBS
    assert parse_dsl_line("think 聚计算器") is None
    assert parse_dsl_line("think: 点1") is None
    assert parse_dsl_line("think：见15×18=270") is None


def test_parse_think_line_variants_and_prose_list_safety() -> None:
    assert parse_think_line("think 聚计算器") == (True, "聚计算器")
    assert parse_think_line("think: 点1") == (True, "点1")
    assert parse_think_line("think：见15×18=270") == (True, "见15×18=270")
    assert parse_think_line("  think   ") == (True, "")
    assert parse_think_line("THINK: focus") == (True, "focus")
    assert parse_think_line("THINK：聚窗口") == (True, "聚窗口")
    assert parse_think_line("`think 点1`") == (True, "点1")

    # Capitalized English prose, Chinese/English prose labels, and Markdown list items
    # must NEVER be misclassified as internal DSL `think` lines.
    for non_think in (
        "Think about how photosynthesis works.",
        "Think: why does this matter?",
        "Thinking carefully",
        "思考：先梳理核心问题",
        "思考: 先梳理核心问题",
        "思考一下再回复",
        "- think 点1",
        "- think carefully before acting",
        "* think through the edge cases",
        "• think before clicking",
        "1. think 点1",
        "1. think about the goal",
        "2) think carefully",
        "1. 思考：明确优先级",
        "- Think: check the logs first",
        "click 200 300",
    ):
        assert parse_think_line(non_think) == (False, ""), non_think


def test_stream_parser_silently_consumes_think_without_events_or_quote_poisoning() -> None:
    parser = DSLStreamParser()
    events = parser.feed('think 聚"计算器\ninspect 520 651\n')
    events.extend(parser.finish())

    assert parser.thoughts == ['聚"计算器']
    assert [e.kind for e in events] == ["begin", "ready"]
    assert events[0].action_id == 1
    assert events[1].verb == "inspect"
    assert events[1].command is not None
    assert events[1].command.args == {"x": 520, "y": 651}


def test_stream_parser_char_by_char_streams_action_immediately_after_think() -> None:
    parser = DSLStreamParser()
    text = "think 点1\nclick 268 742\n"
    ready_at_idx: int | None = None
    all_events = []
    for idx, ch in enumerate(text):
        evs = parser.feed(ch)
        all_events.extend(evs)
        if any(e.kind == "ready" for e in evs) and ready_at_idx is None:
            ready_at_idx = idx
    all_events.extend(parser.finish())

    # Action must be ready on the exact newline terminating `click 268 742`, with zero extra buffering.
    assert ready_at_idx == len(text) - 1
    assert parser.thoughts == ["点1"]
    assert [e.verb for e in all_events] == ["click", "click"]
    assert [e.kind for e in all_events] == ["begin", "ready"]


def test_stream_parser_splits_embedded_action_merged_onto_think_line() -> None:
    # Real Qwen Realtime models occasionally omit the newline after `think ...`,
    # e.g. `think 点1 click 685 632` or `think 聚计算器 inspect 766 480`.
    p1 = DSLStreamParser()
    evs1 = p1.feed("think 点1 click 685 632\n") + p1.finish()
    assert p1.thoughts == ["点1"]
    assert [e.kind for e in evs1] == ["begin", "ready"]
    assert evs1[1].command is not None
    assert evs1[1].command.verb == "click"
    assert evs1[1].command.args == {"x": 685, "y": 632}

    p2 = DSLStreamParser()
    evs2 = p2.feed("think 聚计算器 inspect 766 480\n") + p2.finish()
    assert p2.thoughts == ["聚计算器"]
    assert evs2[-1].command is not None
    assert evs2[-1].command.verb == "inspect"
    assert evs2[-1].command.args == {"x": 766, "y": 480}

    # "不在框内" means "not in crop" (NOT a negation of inspect) — must still split bare `inspect`!
    p3 = DSLStreamParser()
    evs3 = p3.feed("think 不在框内 inspect\n") + p3.finish()
    assert p3.thoughts == ["不在框内"]
    assert evs3[-1].command is not None
    assert evs3[-1].command.verb == "inspect"
    assert evs3[-1].command.args == {}

    # Prose containing verb words without valid structured args must never misfire as commands.
    for prose in ("think 需要click这个按钮", "think open settings next", "think type password later"):
        p4 = DSLStreamParser()
        evs4 = p4.feed(prose + "\n") + p4.finish()
        assert evs4 == [], prose


def test_bracketed_coordinate_tolerance_for_click_and_inspect() -> None:
    c1 = parse_dsl_line("click [684, 632]")
    assert c1 is not None and c1.verb == "click" and c1.args == {"x": 684, "y": 632}

    c2 = parse_dsl_line("click (478, 756)")
    assert c2 is not None and c2.verb == "click" and c2.args == {"x": 478, "y": 756}

    c3 = parse_dsl_line("inspect [765, 478]")
    assert c3 is not None and c3.verb == "inspect" and c3.args == {"x": 765, "y": 478}

    c4 = parse_dsl_line("inspect [649, 173, 852, 764]")
    assert c4 is not None and c4.verb == "inspect" and c4.args == {"x": 649, "y": 173, "w": 203, "h": 591}

    # Unbalanced or out-of-range bracketed coordinates must still be rejected.
    assert parse_dsl_line("click [684, 632") is None
    assert parse_dsl_line("click [1200, 500]") is None

    p = DSLStreamParser()
    evs = p.feed("think 点1 click [684, 632]\n") + p.finish()
    assert p.thoughts == ["点1"]
    assert evs[-1].command is not None
    assert evs[-1].command.verb == "click"
    assert evs[-1].command.args == {"x": 684, "y": 632}


def test_plain_reply_blocks_think_leak_and_preserves_reply_lists() -> None:
    assert plain_reply("think 聚计算器") == ""
    assert plain_reply("think: 点1") == ""
    assert plain_reply("<think>核对中</think>") == ""
    # Strip leading internal think line cleanly so thoughts never leak while real answers survive.
    assert plain_reply("think 见270\n15×18等于270。") == "15×18等于270。"
    assert plain_reply("think 见缺少联系人\n请问你要发给哪位同事？") == "请问你要发给哪位同事？"
    assert plain_reply("<think>\n核对中\n</think>\n请问你要发给哪位同事？") == "请问你要发给哪位同事？"
    assert plain_reply("think 点按钮\nclick 500 500") == ""
    assert plain_reply("```\nthink 聚计算器\n```") == ""
    xml_md = "示例代码：\n```xml\n<think>示例思考</think>\n```"
    assert plain_reply(xml_md) == xml_md
    assert plain_reply("Think about how photosynthesis works.") == "Think about how photosynthesis works."

    # Regression (Round 2 P0-1 / P1-1):
    # - Multi-paragraph Markdown blank lines MUST be preserved intact.
    # - Mixed prose + think + executable DSL action MUST be rejected as "".
    rich_md = "## 诊断结论\n\n原因如下：\n1. 超时过短\n```python\nretry = 3\n```"
    assert plain_reply(rich_md) == rich_md
    assert strip_think_lines("Paragraph 1\n\nParagraph 2") == "Paragraph 1\n\nParagraph 2"
    assert plain_reply("结果如下：\nthink 点这里\nclick 500 500") == ""
    assert plain_reply("好的\nthink 核对\nopen Safari") == ""
    assert plain_reply("结果如下：\nthink 点1 click 500 500") == ""

    # Regression (#1081 review): reply lists & prose labels must NEVER be swallowed,
    # while trailing internal `think` lines after a reply ARE stripped!
    assert (
        plain_reply("think 见15×18=270\n结果如下：\n- 15×18 = 270\nthink 核对完成")
        == "结果如下：\n- 15×18 = 270"
    )
    preserved_replies = [
        "1. 思考：先理清目标\n2. 执行：分步推进",
        "- Think: check the root cause\n- Fix: write a failing test",
        "1. think about what matters\n2. verify the outcome",
        "- think carefully before clicking\n- verify after clicking",
        "思考：这个问题有两个关键点：\n1. 并发安全\n2. 幂等性",
        "Think: why did it fail?\nBecause the cache expired.",
        "建议如下：\n思考：先确认需求\n行动：再编码",
        "Advice:\nthink before you act.\nAlways verify first.",
    ]
    for sample in preserved_replies:
        assert plain_reply(sample) == sample, f"Swallowed reply list/prose: {sample!r} -> {plain_reply(sample)!r}"


def test_extract_multiline_terminal_text_preserves_reply_lists_and_strips_trailing_think() -> None:
    # Trailing internal think line after done must still be excluded.
    raw = "think 见15×18=270\ndone 结果如下：\n- 15×18 = 270\nthink 核对完成"
    cmd = parse_dsl_line("done 结果如下：")
    assert cmd is not None
    assert extract_multiline_terminal_text(raw, cmd) == "结果如下：\n- 15×18 = 270"

    # Multiline done merged onto a think line still recovers lines 2..N and stops at trailing think.
    raw_merged = "think 见结果 done 总结如下：\n- 第一点\n- 第二点\nthink 收尾\n"
    p = DSLStreamParser()
    evs = p.feed(raw_merged) + p.finish()
    done_cmd = next(e.command for e in evs if e.kind == "ready" and e.command is not None)
    assert extract_multiline_terminal_text(raw_merged, done_cmd) == "总结如下：\n- 第一点\n- 第二点"

    # Regression (#1081 review): numbered/bulleted lists & prose labels inside `done` must NEVER be truncated!
    list_cases = [
        (
            "done 给你三条建议：\n1. 思考：先明确目标\n2. 拆解：列出关键步骤\n3. 验证：检查结果",
            "done 给你三条建议：",
            "给你三条建议：\n1. 思考：先明确目标\n2. 拆解：列出关键步骤\n3. 验证：检查结果",
        ),
        (
            "done Three tips:\n- Think: understand the root cause\n- Practice: test edge cases\n- Review: check diffs",
            "done Three tips:",
            "Three tips:\n- Think: understand the root cause\n- Practice: test edge cases\n- Review: check diffs",
        ),
        (
            "done Steps:\n1. think carefully about edge cases\n2. implement the fix\n3. run tests",
            "done Steps:",
            "Steps:\n1. think carefully about edge cases\n2. implement the fix\n3. run tests",
        ),
        (
            "done 总结如下：\n思考：为什么会失败？因为缓存超时。\n建议：调大超时时间。",
            "done 总结如下：",
            "总结如下：\n思考：为什么会失败？因为缓存超时。\n建议：调大超时时间。",
        ),
        (
            "done Advice:\nthink about the root cause first,\nthen verify your fix with tests.",
            "done Advice:",
            "Advice:\nthink about the root cause first,\nthen verify your fix with tests.",
        ),
    ]
    for raw_text, first_line, expected in list_cases:
        c = parse_dsl_line(first_line)
        assert c is not None
        actual = extract_multiline_terminal_text(raw_text, c)
        assert actual == expected, f"Truncated multiline reply: {actual!r} != {expected!r}"

    # Regression (P1-3): multiline <think>...</think> blocks before `done` must neither truncate
    # lines 2..N nor match a `done` line inside <think> and leak `</think>`.
    raw_close_done = "<think>\n先核对数据\n</think> done 总结如下：\n- 第一点\n- 第二点\n"
    p_cd = DSLStreamParser()
    evs_cd = p_cd.feed(raw_close_done) + p_cd.finish()
    cmd_cd = next(e.command for e in evs_cd if e.kind == "ready" and e.command is not None)
    assert extract_multiline_terminal_text(raw_close_done, cmd_cd) == "总结如下：\n- 第一点\n- 第二点"

    raw_dup_done = "<think>\ndone OK\n</think>\ndone OK\n- details\n"
    p_dd = DSLStreamParser()
    evs_dd = p_dd.feed(raw_dup_done) + p_dd.finish()
    cmd_dd = next(e.command for e in evs_dd if e.kind == "ready" and e.command is not None)
    assert extract_multiline_terminal_text(raw_dup_done, cmd_dd) == "OK\n- details"

    # Regression (Round 2 P2-1): inline <think> followed by code fence must toggle scan_in_fence cleanly.
    raw_fence_after_think = "<think>ok</think> ```\ndone inside fence\n```\ndone real\n- line 2\n"
    cmd_real = parse_dsl_line("done real")
    assert cmd_real is not None
    assert extract_multiline_terminal_text(raw_fence_after_think, cmd_real) == "real\n- line 2"


def test_think_parser_overhead_is_sub_millisecond() -> None:
    n = 2000
    t0 = time.perf_counter()
    for _ in range(n):
        p = DSLStreamParser()
        evs = p.feed("think 聚计算器\ninspect 520 651\n")
        evs.extend(p.finish())
        assert p.thoughts == ["聚计算器"]
        assert evs[-1].verb == "inspect"
    per_step_ms = (time.perf_counter() - t0) * 1000.0 / n
    assert per_step_ms < 0.2


def test_qwen_direct_think_channel_zero_client_side_effects_and_recorded_in_replay(tmp_path, monkeypatch) -> None:
    async def _run() -> None:
        from freefall.config import Config
        from freefall.live.qwen_direct import QwenDirectLiveAgent
        from freefall.server.session import HEADER, Session
        from freefall.stardive.private_replay import replay_root
        from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        assert replay_root().is_relative_to(tmp_path)

        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", provider="fake:scripted", decider="local")
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")

        adapter = _StubAdapter(
            [
                "think 聚计算器\ninspect 520 651\n",
                "think 点1\nclick 500 500\n",
                "think 见15×18=270\ndone 15×18 等于 270。\n",
            ]
        )
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            record_replay=True,
        )
        session.live = agent
        await agent.start()
        session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))

        await agent.run_text_once("用计算器算15×18")
        say_texts = [(m.get("data") or {}).get("text", "") for m in ws.messages if m.get("type") == "say"]
        assert any("270" in t for t in say_texts)
        assert not any("think" in t.lower() or "聚计算器" in t or "见15×18=270" in t for t in say_texts)

        cmd_lines = [
            c["line"]
            for m in ws.messages
            if m.get("type") == "computer.commands"
            for c in (m.get("data") or {}).get("cmds", [])
        ]
        assert cmd_lines == ["click 640 400"]
        assert agent.context._visible_live_notes() == ""

        await agent.close()

        index_files = list(tmp_path.rglob("index.html"))
        assert index_files
        html = index_files[0].read_text(encoding="utf-8")
        raw = html.split('<script id="trace" type="application/json">', 1)[1].split("</script>", 1)[0]
        rows = json.loads(raw)["events"]
        end_rows = [r for r in rows if r.get("kind") == "model_end"]
        assert [r.get("thoughts") for r in end_rows] == [["聚计算器"], ["点1"], ["见15×18=270"]]

    asyncio.run(_run())


def test_think_layer_handles_xml_think_tags_multiline_and_no_streaming_leak() -> None:
    p1 = DSLStreamParser()
    evs1 = p1.feed("<think>点输入框</think> click 500 500\n") + p1.finish()
    assert p1.thoughts == ["点输入框"]
    ready1 = [e.command for e in evs1 if e.kind == "ready" and e.command is not None]
    assert len(ready1) == 1 and ready1[0].verb == "click" and ready1[0].args == {"x": 500, "y": 500}

    p2 = DSLStreamParser()
    raw = '<think>\n先找输入框\ntype 不要流式泄漏\ndone 不要提前结束\n"未闭合引号\n</think>\nclick 620 740\n'
    all_evs = []
    for ch in raw:
        all_evs.extend(p2.feed(ch))
    all_evs.extend(p2.finish())
    assert not any(e.verb in ("type", "done") for e in all_evs), f"Leaked events from <think>: {all_evs}"
    assert p2.thoughts and "先找输入框" in p2.thoughts[0]
    ready2 = [e.command for e in all_evs if e.kind == "ready" and e.command is not None]
    assert len(ready2) == 1 and ready2[0].verb == "click" and ready2[0].args == {"x": 620, "y": 740}

    p3 = DSLStreamParser()
    evs3 = p3.feed("<think>\n只思考未闭合") + p3.finish()
    assert evs3 == []
    assert p3.thoughts == ["只思考未闭合"]

    # Multiple inline <think> tags on the same line (P2-3)
    p4 = DSLStreamParser()
    evs4 = p4.feed("<think>a</think> <think>b</think> click 500 500\n") + p4.finish()
    assert p4.thoughts == ["a", "b"]
    ready4 = [e.command for e in evs4 if e.kind == "ready" and e.command is not None]
    assert len(ready4) == 1 and ready4[0].verb == "click" and ready4[0].args == {"x": 500, "y": 500}

    # Inline <think> immediately preceding a code fence (with or without language) must not invert fence state (P2-3)
    fenced = "<think>核对中</think> ```python\nprint(1)\n```\n普通说明"
    assert strip_think_lines(fenced) == "```python\nprint(1)\n```\n普通说明"
    fenced_bare = "<think>核对中</think> ```\nprint(1)\n```\n普通说明"
    assert strip_think_lines(fenced_bare) == "```\nprint(1)\n```\n普通说明"


def test_think_layer_embedded_actions_and_english_tc_negation_guards() -> None:
    cases = [
        ("think 输入祝福 type 祝你新年快乐！\n", ["输入祝福"], "type", {"text": "祝你新年快乐！"}),
        ("think 开飞书 open 飞书\n", ["开飞书"], "open", {"text": "飞书"}),
        ("think 见已发 done 已发送新年祝福。\n", ["见已发"], "done", {"text": "已发送新年祝福。"}),
        (
            "think 多个同名 ask 发给哪位？ | 姜廷瑞 | 姜明\n",
            ["多个同名"],
            "ask",
            {"text": "发给哪位？", "options": ["姜廷瑞", "姜明"]},
        ),
        ("think 输入祝福 | type 祝你新年快乐\n", ["输入祝福"], "type", {"text": "祝你新年快乐"}),
        ("think 聚窗口 -> inspect 500 500\n", ["聚窗口"], "inspect", {"x": 500, "y": 500}),
        ("think 点发送；click 910 920\n", ["点发送"], "click", {"x": 910, "y": 920}),
        ("think 按回车 key enter\n", ["按回车"], "key", {"combo": "enter"}),
        ("think focus -> key cmd+k\n", ["focus"], "key", {"combo": "cmd+k"}),
    ]
    for raw, exp_th, exp_verb, exp_args in cases:
        p = DSLStreamParser()
        evs = p.feed(raw) + p.finish()
        assert p.thoughts == exp_th, (raw, p.thoughts)
        ready = [e.command for e in evs if e.kind == "ready" and e.command is not None]
        assert len(ready) == 1, (raw, ready)
        assert ready[0].verb == exp_verb and ready[0].args == exp_args, (raw, ready[0])

    # Security, Simplified/Traditional Chinese, and English negation/uncertainty/past guards:
    # NEVER split and execute an action discussed negatively, hypothetically, or in past tense!
    for dangerous in (
        # High-risk verbs
        "think 不要 quit_self",
        "think 同意 confirm_allow",
        "think 拒绝 confirm_deny",
        "think 退出 quit_self",
        # Simplified & Traditional Chinese negations / past tense
        "think 别 done 已完成",
        "think 不要 open 浏览器",
        "think 是否需要 type 密码",
        "think 勿 click 500 500",
        "think 別 click 500 500",
        "think 不能 key cmd+w",
        "think 暫不 open 浏览器",
        "think 切勿 -> click 500 500",
        "think 上一步已经 click 500 500",
        "think 刚才试过 click 500 500",
        # English negations / prohibitions / uncertainty / alternatives / past tense (#1081 review!)
        "think don't click 500 500",
        "think don’t click 500 500",
        "think do not click 500 500",
        "think DO NOT key cmd+q",
        "think Don't key cmd+w",
        "think shouldn't click 500 500",
        "think should not wait 500",
        "think never click 500 500",
        "think avoid click 500 500",
        "think cannot click 500 500",
        "think can't key escape",
        "think won't click 500 500",
        "think mustn't click 500 500",
        "think not click 500 500",
        "think no need to click 500 500",
        "think refrain from click 500 500",
        "think without click 500 500",
        "think instead of click 500 500",
        "think rather than click 500 500",
        "think whether to click 500 500",
        "think should I click 500 500?",
        "think maybe not inspect 500 500",
        "think already tried click 500 500",
        "think don't -> click 500 500",
        "think do not | open Safari",
        "think never; key cmd+q",
        # English prose noun phrases ("the key space/tab/return") and free-text prose
        "think find the key space",
        "think check the key tab",
        "think look at the key return",
        "think open settings next",
        "think type password later",
        # Round 1 P1-1: English key/inspect/wait prose must NEVER mis-execute
        "think focus on key details",
        "think check key metrics",
        "think review key points.",
        "think find key a",
        "think need key space",
        "think nothing to inspect",
        "think need to inspect",
        "think hard to inspect",
        "think page says wait 30",
        "think focus -> key details",
        # Round 1 P1-2: broader Chinese/English negations, uncertainty, deferred, descriptive thoughts
        "think 不 click 500 500",
        "think 不点 click 500 500",
        "think 不需要 click 500 500",
        "think 不需要 open Safari",
        "think 不想 click 500 500",
        "think 不会 click 500 500",
        "think 不确定 click 500 500",
        "think 没有 click 500 500",
        "think 没有 done",
        "think 无法 click 500 500",
        "think 放弃 click 500 500",
        "think 取消 click 500 500",
        "think 误触 click 500 500",
        "think 可能 click 500 500",
        "think 暂时不 click 500 500",
        "think 稍后 click 500 500",
        "think 界面显示 done 状态",
        "think 提示语是 type 密码",
        "think 按钮写着 clear",
        "think 菜单显示 open 文件",
        "think nothing -> click 500 500",
        "think cancel click 500 500",
        "think abort click 500 500",
        "think dangerous to click 500 500",
        "think might click 500 500",
        "think could click 500 500",
        "think probably click 500 500",
        "think wait until loaded -> click 500 500",
        "think after login click 500 500",
        "think log says: click 500 500",
        'think 按钮写着"click 500 500"',
    ):
        p = DSLStreamParser()
        evs = p.feed(dangerous + "\n") + p.finish()
        assert evs == [], f"Dangerous/negated thought misfired: {dangerous!r} -> {evs}"


def test_think_layer_micro_syntax_tolerance_parens_and_period() -> None:
    for line, verb, args in (
        ("click(500, 500)", "click", {"x": 500, "y": 500}),
        ("click[500, 500]", "click", {"x": 500, "y": 500}),
        ("inspect(500, 500)", "inspect", {"x": 500, "y": 500}),
        ("inspect[100, 200, 300, 400]", "inspect", {"x": 100, "y": 200, "w": 300, "h": 400}),
        ("drag(100, 200, 300, 400)", "drag", {"x1": 100, "y1": 200, "x2": 300, "y2": 400}),
        ("drag [100, 200, 300, 400]", "drag", {"x1": 100, "y1": 200, "x2": 300, "y2": 400}),
        ("scroll(500, 500, 0, -300)", "scroll", {"x": 500, "y": 500, "dx": 0, "dy": -300}),
        ("scroll 500 500 0 -300.", "scroll", {"x": 500, "y": 500, "dx": 0, "dy": -300}),
        ("click 500 500.", "click", {"x": 500, "y": 500}),
        ("type hello.", "type", {"text": "hello."}),
    ):
        cmd = parse_dsl_line(line)
        assert cmd is not None and cmd.verb == verb and cmd.args == args, (line, cmd)


def test_strip_think_lines_preserves_dsl_and_reply_lists() -> None:
    assert strip_think_lines("think 点1\nclick 500 500\n") == "click 500 500"
    assert strip_think_lines("<think>\n内部思考\n</think>\ntype 你好\n") == "type 你好"
    assert strip_think_lines("think 输入祝福 type 祝你新年快乐\n") == "type 祝你新年快乐"
    # Negated English thought must NOT emit an action through strip_think_lines either!
    assert strip_think_lines("think don't click 500 500\n") == ""
    # Reply lists must remain intact.
    assert strip_think_lines("1. 思考：先分析\n2. 行动：再执行") == "1. 思考：先分析\n2. 行动：再执行"
    assert strip_think_lines("- Think: check logs\n- Fix: add test") == "- Think: check logs\n- Fix: add test"
