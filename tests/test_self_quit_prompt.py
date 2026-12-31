"""Tests for pure StarDive self-quit prompt rules (dynamically injected only when app.quit is supported)."""

from __future__ import annotations

import re

from freefall.stardive import context as stardive_context


def test_self_quit_prompt_constants_exist_and_keep_default_prompt_clean():
    assert "quit_self" not in stardive_context.DEFAULT_SYSTEM_PROMPT

    cmd_line = stardive_context.SELF_QUIT_PROMPT_COMMAND
    rule_tpl = stardive_context.SELF_QUIT_PROMPT_RULE

    assert isinstance(cmd_line, str) and cmd_line.startswith("- quit_self")
    assert "\n" not in cmd_line
    assert "不带参数" in cmd_line and "确认" in cmd_line
    assert isinstance(rule_tpl, str) and "{next_rule}" in rule_tpl and rule_tpl.endswith("\n")

    for rule_no in (13, 14, 15, 16):
        rendered = rule_tpl.format(next_rule=rule_no)
        assert rendered.startswith(f"{rule_no}.")
    rendered = rule_tpl.format(next_rule=14)
    assert "quit_self" in rendered
    assert "StarDive" in rendered
    assert "退出你自己" in rendered
    assert "不带参数" in rendered
    assert "前置操作" in rendered and "核实" in rendered
    assert "菜单栏" in rendered and "托盘" in rendered
    # Must distinguish other apps, sign-out, ambiguous phrases, untrusted screen text, and DSL-safe done replies.
    assert "其他应用" in rendered
    assert "退出登录" in rendered or "账号" in rendered
    assert "ask" in rendered
    assert "不可信" in rendered or "屏幕" in rendered
    assert "done" in rendered
    # Canonical StarDive naming only.
    assert not re.search(r"sky[\s_-]*dive", cmd_line + "\n" + rendered, re.I)
