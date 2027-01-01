"""Tests for zero-overhead silent `think` cognitive channel in DSLStreamParser."""

from __future__ import annotations

import json
import time

import pytest

from freefall.stardive.dsl import (
    STREAMABLE_TEXT_VERBS,
    VERBS,
    DSLStreamParser,
    extract_multiline_terminal_text,
    parse_dsl_line,
    parse_think_line,
    plain_reply,
)


def test_think_is_not_an_executable_or_streamable_verb() -> None:
    assert "think" not in VERBS
    assert "think" not in STREAMABLE_TEXT_VERBS
    assert parse_dsl_line("think 聚计算器") is None
    assert parse_dsl_line("think: 点1") is None
    assert parse_dsl_line("think：见15×18=270") is None


def test_parse_think_line_variants_and_english_prose_safety() -> None:
    assert parse_think_line("think 聚计算器") == (True, "聚计算器")
    assert parse_think_line("think: 点1") == (True, "点1")
    assert parse_think_line("think：见15×18=270") == (True, "见15×18=270")
    assert parse_think_line("  think   ") == (True, "")
    assert parse_think_line("THINK: focus") == (True, "focus")
    # Capitalized English prose without colon must NOT be mistaken for a DSL think line.
    assert parse_think_line("Think about how photosynthesis works.") == (False, "")
    assert parse_think_line("click 200 300") == (False, "")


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


def test_plain_reply_blocks_think_leak_but_keeps_english_prose() -> None:
    assert plain_reply("think 聚计算器") == ""
    assert plain_reply("think: 点1") == ""
    # Strip internal think line cleanly so thoughts never leak while real answers survive.
    assert plain_reply("think 见270\n15×18等于270。") == "15×18等于270。"
    assert plain_reply("```\nthink 聚计算器\n```") == ""
    xml_md = "示例代码：\n```xml\n<think>示例思考</think>\n```"
    assert plain_reply(xml_md) == xml_md
    assert plain_reply("Think about how photosynthesis works.") == "Think about how photosynthesis works."


def test_extract_multiline_terminal_text_never_leaks_leading_or_trailing_think() -> None:
    raw = "think 见15×18=270\ndone 结果如下：\n- 15×18 = 270\nthink 核对完成"
    cmd = parse_dsl_line("done 结果如下：")
    assert cmd is not None
    assert extract_multiline_terminal_text(raw, cmd) == "结果如下：\n- 15×18 = 270"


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
    # Pure in-memory parsing must stay well below 0.2 ms per step (typically ~0.005 ms).
    assert per_step_ms < 0.2


@pytest.mark.asyncio
async def test_qwen_direct_think_channel_zero_client_side_effects_and_recorded_in_replay(tmp_path, monkeypatch) -> None:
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


def test_default_system_prompt_micro_thought_rules_and_invariants() -> None:
    import re

    from freefall.stardive.context import DEFAULT_SYSTEM_PROMPT

    # `think` is a silent pre-action line, NOT a standalone command in Available commands.
    assert "- think " not in DEFAULT_SYSTEM_PROMPT
    assert "think" in DEFAULT_SYSTEM_PROMPT
    assert "never `think` alone" in DEFAULT_SYSTEM_PROMPT.lower()
    assert "never `<tool_call>` xml" in DEFAULT_SYSTEM_PROMPT.lower()
    assert "pure q&a/writing" in DEFAULT_SYSTEM_PROMPT.lower()

    # Preserve 0..8 numbering and anchor ending.
    rule_nums = [int(m.group(1)) for m in re.finditer(r"(?m)^(\d+)\.\s", DEFAULT_SYSTEM_PROMPT)]
    assert rule_nums == list(range(9)), f"Rule numbering drifted: {rule_nums}"
    assert DEFAULT_SYSTEM_PROMPT.rstrip().endswith("End with `done`.")

    def _rule(num: int) -> str:
        m = re.search(rf"(?m)^{num}\.\s+(.*?)(?=^{num + 1}\.\s|\Z)", DEFAULT_SYSTEM_PROMPT, re.S)
        assert m is not None
        return m.group(1)

    rule6 = _rule(6)
    assert "think 见<" in rule6
    assert "核<目标>" in rule6
    assert "instead of `done`" in rule6

    rule7 = _rule(7)
    assert "think 聚<" in rule7
    assert "think 点<" in rule7
    assert "think 不在框内" in rule7
    assert "bare `inspect`" in rule7

    # Stay strictly app-agnostic & OS-neutral.
    lower = DEFAULT_SYSTEM_PROMPT.lower()
    for forbidden in ("calculator", "计算器", "wechat", "微信", "macos"):
        assert forbidden not in lower, f"Prompt leaked app/OS token: {forbidden!r}"
    assert "Windows" not in DEFAULT_SYSTEM_PROMPT


def test_prompt_micro_thought_examples_parse_silently_through_dsl_stream_parser() -> None:
    samples = [
        ("think 聚窗口\ninspect 760 480\n", ["聚窗口"], "inspect", {"x": 760, "y": 480}),
        ("think 点确认\nclick 480 758\n", ["点确认"], "click", {"x": 480, "y": 758}),
        ("think 不在框内\ninspect\n", ["不在框内"], "inspect", {}),
        ("think 见已开启核目标\ndone 目标已开启。\n", ["见已开启核目标"], "done", {"text": "目标已开启。"}),
    ]
    for raw, expected_thoughts, expected_verb, expected_args in samples:
        parser = DSLStreamParser()
        events = parser.feed(raw)
        events.extend(parser.finish())
        assert parser.thoughts == expected_thoughts
        cmds = [ev.command for ev in events if ev.kind == "ready" and ev.command is not None]
        assert len(cmds) == 1
        assert cmds[0].verb == expected_verb
        assert cmds[0].args == expected_args


def test_think_layer_handles_xml_think_tags_multiline_and_no_streaming_leak() -> None:
    # Single-line <think>...</think> followed by command
    p1 = DSLStreamParser()
    evs1 = p1.feed("<think>点输入框</think> click 500 500\n") + p1.finish()
    assert p1.thoughts == ["点输入框"]
    ready1 = [e.command for e in evs1 if e.kind == "ready" and e.command is not None]
    assert len(ready1) == 1 and ready1[0].verb == "click" and ready1[0].args == {"x": 500, "y": 500}

    # Multi-line <think>...</think> containing verb-like text and unclosed quote MUST NOT stream or leak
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

    # Unclosed <think> at EOF must capture thought and emit zero commands
    p3 = DSLStreamParser()
    evs3 = p3.feed("<think>\n只思考未闭合") + p3.finish()
    assert evs3 == []
    assert p3.thoughts == ["只思考未闭合"]


def test_think_layer_structured_prefixes_and_prose_safety() -> None:
    for line, expected in (
        ("`think 点1`", "点1"),
        ("- think 点1", "点1"),
        ("1. think 点1", "点1"),
        ("Think: 点1", "点1"),
        ("THINK：聚窗口", "聚窗口"),
        ("思考：点发送", "点发送"),
        ("思考: 点发送", "点发送"),
    ):
        ok, body = parse_think_line(line)
        assert ok is True and body == expected, (line, ok, body)

    # Natural English/Chinese prose without explicit structured marker must NOT be eaten as think.
    for prose in ("Think about it", "Thinking carefully", "思考一下再回复"):
        ok, _ = parse_think_line(prose)
        assert ok is False, prose


def test_think_layer_embedded_type_open_done_ask_and_security_guards() -> None:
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
    ]
    for raw, exp_th, exp_verb, exp_args in cases:
        p = DSLStreamParser()
        evs = p.feed(raw) + p.finish()
        assert p.thoughts == exp_th, (raw, p.thoughts)
        ready = [e.command for e in evs if e.kind == "ready" and e.command is not None]
        assert len(ready) == 1, (raw, ready)
        assert ready[0].verb == exp_verb and ready[0].args == exp_args, (raw, ready[0])

    # Security & negation guards: NEVER split high-risk confirm/quit_self or negated thoughts!
    for dangerous in (
        "think 不要 quit_self",
        "think 同意 confirm_allow",
        "think 拒绝 confirm_deny",
        "think 退出 quit_self",
        "think 别 done 已完成",
        "think 不要 open 浏览器",
        "think 是否需要 type 密码",
        "think 勿 click 500 500",
        "think open settings next",
        "think type password later",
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
        ("click 500 500.", "click", {"x": 500, "y": 500}),
        ("type hello.", "type", {"text": "hello."}),
    ):
        cmd = parse_dsl_line(line)
        assert cmd is not None and cmd.verb == verb and cmd.args == args, (line, cmd)


def test_think_layer_plain_reply_strips_think_and_recovers_multiline_done() -> None:
    from freefall.stardive.dsl import strip_think_lines

    # Leading think + natural prose -> strips think, keeps clean prose (no leak, no false no_command!)
    assert plain_reply("think 见缺少联系人\n请问你要发给哪位同事？") == "请问你要发给哪位同事？"
    assert plain_reply("<think>\n核对中\n</think>\n请问你要发给哪位同事？") == "请问你要发给哪位同事？"
    # Think ONLY -> empty (never leak think to user!)
    assert plain_reply("think 见缺少联系人") == ""
    assert plain_reply("<think>核对中</think>") == ""
    # Think + DSL command -> empty (not a plain reply)
    assert plain_reply("think 点按钮\nclick 500 500") == ""

    # Multiline done merged onto a think line still recovers lines 2..N and stops at trailing think
    raw_merged = "think 见结果 done 总结如下：\n- 第一点\n- 第二点\nthink 收尾\n"
    p = DSLStreamParser()
    evs = p.feed(raw_merged) + p.finish()
    done_cmd = next(e.command for e in evs if e.kind == "ready" and e.command is not None)
    assert extract_multiline_terminal_text(raw_merged, done_cmd) == "总结如下：\n- 第一点\n- 第二点"

    # strip_think_lines preserves pure DSL and removes think/<think> blocks
    assert strip_think_lines("think 点1\nclick 500 500\n") == "click 500 500"
    assert strip_think_lines("<think>\n内部思考\n</think>\ntype 你好\n") == "type 你好"
    assert strip_think_lines("think 输入祝福 type 祝你新年快乐\n") == "type 祝你新年快乐"
