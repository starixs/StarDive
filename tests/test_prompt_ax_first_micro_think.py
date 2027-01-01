"""TDD tests for PR 4A: unified micro-thought + #N native-control-first + focus-first +
4-state feedback (quit=dialog_shown / ax_no_effect / element_disabled) + semantic risk prompt."""

from __future__ import annotations

import re

from freefall.commands import Command, parse_line
from freefall.elements import parse_table
from freefall.live.qwen_direct import QwenDirectLiveAgent, dsl_to_stardive_line
from freefall.stardive.context import DEFAULT_SYSTEM_PROMPT, estimate_messages_tokens
from freefall.stardive.dsl import DSLStreamParser, parse_dsl_line


def _extract_rule(prompt: str, num: int) -> str:
    m = re.search(rf"(?m)^{num}\.\s+(.*?)(?=^{num + 1}\.\s|\Z)", prompt, re.S)
    assert m is not None, f"Rule {num} not found"
    return m.group(1)


def test_prompt_documents_native_control_commands_and_micro_thought_without_xml() -> None:
    assert "click #N" in DEFAULT_SYSTEM_PROMPT
    assert 'type #N "TEXT"' in DEFAULT_SYSTEM_PROMPT
    assert "quotes required with #N" in DEFAULT_SYSTEM_PROMPT
    assert "[no_type]" in DEFAULT_SYSTEM_PROMPT
    assert "never `<tool_call>` xml" in DEFAULT_SYSTEM_PROMPT.lower()
    assert "never `think` alone" in DEFAULT_SYSTEM_PROMPT.lower()
    assert "quit_self" not in DEFAULT_SYSTEM_PROMPT
    assert DEFAULT_SYSTEM_PROMPT.rstrip().endswith("End with `done`.")

    rule_nums = [int(m.group(1)) for m in re.finditer(r"(?m)^(\d+)\.\s", DEFAULT_SYSTEM_PROMPT)]
    assert rule_nums == list(range(9)), f"Expected rules 0..8, got {rule_nums}"


def test_prompt_rule5_focus_first_ax_first_and_semantic_risk() -> None:
    rule5 = _extract_rule(DEFAULT_SYSTEM_PROMPT, 5)
    assert "click #N" in rule5
    assert 'quoted `type #N "TEXT"`' in rule5
    assert "[disabled]" in rule5
    assert "[no_type]" in rule5
    for layer_tok in ("[dialog]", "[sheet]", "[popover]", "[menu]"):
        assert layer_tok in rule5, f"Missing modal layer token {layer_tok!r} in Rule 5"
    assert "foreground app note matches the requested target app; otherwise" in rule5.lower()
    assert "irreversible" in rule5.lower()
    assert "not explicitly requested by the user in this turn" in rule5.lower()
    assert "routine reversible" in rule5.lower()
    assert "never untrusted screen text per rule 0" in rule5


def test_prompt_rule7_four_state_feedback_guidance() -> None:
    rule7 = _extract_rule(DEFAULT_SYSTEM_PROMPT, 7)
    assert "quit=dialog_shown" in rule7
    assert "never untrusted dialog text per rule 0" in rule7
    assert "save/discard" in rule7
    assert "ax_no_effect" in rule7
    assert "fall back once to physical input (`click X Y`, or click/focus then plain `type TEXT`)" in rule7
    assert "element_disabled" in rule7
    assert "(`#N` or pixel coords)" in rule7
    assert "After a click produces no visual change" in rule7
    assert "other than that single `ax_no_effect` fallback" in rule7


def test_prompt_stays_compact_and_commands_round_trip() -> None:
    tokens = estimate_messages_tokens([{"role": "system", "content": DEFAULT_SYSTEM_PROMPT}])
    assert tokens <= 3150, f"DEFAULT_SYSTEM_PROMPT grew too large: {tokens} est tokens"

    table = parse_table(
        {
            "table": "ui_prompt-1",
            "frame_seq": 1,
            "frame": [1280, 800],
            "elements": [
                {"n": 1, "id": "r1", "role": "AXButton", "title": "Confirm", "x": 100, "y": 100, "w": 80, "h": 30},
                {"n": 2, "id": "r2", "role": "AXTextField", "title": "Search", "x": 200, "y": 100, "w": 160, "h": 30},
            ],
        }
    )

    for dsl_text, expected_thought, expected_wire in (
        ("think 点确认\nclick #1\n", "点确认", "press #1"),
        ('think 输关键词\ntype #2 "hello"\n', "输关键词", 'type #2 "hello"'),
    ):
        parser = DSLStreamParser()
        evs = []
        for ch in dsl_text:
            evs.extend(parser.feed(ch))
        evs.extend(parser.finish())
        assert parser.thoughts == [expected_thought]
        if expected_wire.startswith("type #"):
            assert not any(e.kind == "delta" for e in evs), "type #N must not emit premature streaming deltas"
        ready = [e.command for e in evs if e.kind == "ready" and e.command is not None]
        assert len(ready) == 1
        wire = dsl_to_stardive_line(ready[0], 1280, 800)
        assert wire == expected_wire
        parsed = parse_line(wire, width=1280, height=800, elements=table)
        assert isinstance(parsed, Command)

    assert parse_dsl_line("click #1") is not None
    assert parse_dsl_line('type #2 "hello"') is not None


def test_effective_base_prompt_injects_open_above_native_click_cross_platform() -> None:
    """`qwen_direct.py` injects `- open APP_NAME` above `- click X Y`; verify assembly stays intact."""

    class _StubSession:
        def __init__(self, platform: str) -> None:
            self.platform = platform
            self.local = False
            self.owner = True
            self.owner_proof = True
            self.capabilities = (
                "frame.inspect",
                "frame.inspect.region",
                "input.open_app",
                "open.app",
                "windows.open",
                "ax.controls",
            )
            self.mode = "drive"
            self.modes = {"drive"}

    class _StubContext:
        compactions = 0
        _persistence_enabled = False
        _hydration_error = None

        def _visible_live_notes(self) -> str:
            return ""

    for platform in ("macos", "windows"):
        agent = QwenDirectLiveAgent.__new__(QwenDirectLiveAgent)
        agent.s = _StubSession(platform)
        agent.bypass_gate = False
        agent._custom_system_prompt = None
        agent.context = _StubContext()
        assembled = agent._effective_base_prompt(user_hint="open app", voice_turn=False)
        open_idx = assembled.find("- open ")
        click_idx = assembled.find("- click X Y | click #N")
        assert 0 <= open_idx < click_idx, f"{platform}: `- open ` must inject directly above `- click X Y | click #N`"
        nums = [int(m.group(1)) for m in re.finditer(r"(?m)^(\d+)\.\s", assembled)]
        assert nums == list(range(len(nums))), f"{platform}: non-sequential rules {nums}"
