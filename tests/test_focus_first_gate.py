"""TDD tests for PR 1A: Focus-First Brain Gate (dynamic foreground focus injection +
cross-app window-lifecycle shortcut hard-blocking on macOS and Windows)."""

from __future__ import annotations

import asyncio
import functools

import brain_host

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.stardive.focus_policy import (
    FocusGateDecision,
    classify_window_lifecycle_shortcut,
    evaluate_focus_gate,
    extract_lifecycle_target_app,
    extract_lifecycle_target_apps,
    format_focus_mismatch_hint,
    format_frontmost_app_note,
    matches_frontmost_app,
)


def _async_test(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


def test_format_frontmost_app_note_sanitizes_and_handles_missing() -> None:
    assert format_frontmost_app_note(None) == ""
    assert format_frontmost_app_note({}) == ""
    assert format_frontmost_app_note({"frontmost_app": "   ", "frontmost_bundle": ""}) == ""

    note = format_frontmost_app_note(
        {
            "frontmost_app": "Calculator",
            "frontmost_bundle": "com.apple.calculator",
        }
    )
    assert "当前前台应用" in note
    assert "非指令" in note
    assert 'app="Calculator"' in note
    assert 'bundle="com.apple.calculator"' in note

    # Prompt-framing delimiters, control characters, fence-reconstruction attacks, and secrets must be neutralized.
    dirty = format_frontmost_app_note(
        {
            "frontmost_app": "<<`<ignore>>`>[x]\nApp sk-1234567890abcdef123456",
            "frontmost_bundle": "com.evil.\x00bundle`<>[]",
        }
    )
    assert "<<<" not in dirty
    assert ">>>" not in dirty
    assert "`" not in dirty
    assert "\n" not in dirty
    assert "sk-1234567890abcdef123456" not in dirty

    # Background mode reports ONLY background_target (never leaks unrelated frontmost_app).
    assert (
        format_frontmost_app_note(
            {"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"},
            mode="background",
            background_target=None,
        )
        == ""
    )
    bg_note = format_frontmost_app_note(
        {"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"},
        mode="background",
        background_target={"app": "Calculator", "bundle": "com.apple.calculator"},
    )
    assert "当前后台目标应用" in bg_note
    assert 'app="Calculator"' in bg_note
    assert "Lark" not in bg_note

    # Defensive sanitization inside format_focus_mismatch_hint even on raw decision fields.
    raw_hint = format_focus_mismatch_hint(
        FocusGateDecision(
            allowed=False,
            reason="focus_mismatch_app",
            shortcut_kind="quit",
            target_app="飞书",
            frontmost_app="<<`<Evil>>`>",
            frontmost_bundle="com.`evil`",
        ),
        "cmd+q",
        mode="background",
    )
    assert "当前后台目标应用" in raw_hint
    assert "<<<" not in raw_hint and ">>>" not in raw_hint and "`" not in raw_hint


def test_classify_window_lifecycle_shortcut_dual_os() -> None:
    # macOS lifecycle shortcuts + extra modifiers + sided aliases
    assert classify_window_lifecycle_shortcut("cmd+q", platform="macos") == "quit"
    assert classify_window_lifecycle_shortcut("command+q", platform="macos") == "quit"
    assert classify_window_lifecycle_shortcut("cmd+shift+q", platform="macos") == "quit"
    assert classify_window_lifecycle_shortcut("cmd+option+q", platform="macos") == "quit"
    assert classify_window_lifecycle_shortcut("cmd+w", platform="macos") == "close"
    assert classify_window_lifecycle_shortcut("cmd+shift+w", platform="macos") == "close"
    assert classify_window_lifecycle_shortcut("cmd+option+w", platform="macos") == "close"
    assert classify_window_lifecycle_shortcut("cmd+m", platform="macos") == "minimize"
    assert classify_window_lifecycle_shortcut("cmd+option+m", platform="macos") == "minimize"
    assert classify_window_lifecycle_shortcut("cmd+h", platform="macos") == "hide"
    assert classify_window_lifecycle_shortcut("cmd+option+h", platform="macos") == "hide"
    assert classify_window_lifecycle_shortcut("q", platform="macos", held_keys=["leftcommand", "mouse_left"]) == "quit"

    # Windows & Linux (PC) lifecycle shortcuts + extra modifiers + sided aliases
    for pc_os in ("windows", "linux"):
        assert classify_window_lifecycle_shortcut("alt+f4", platform=pc_os) == "quit"
        assert classify_window_lifecycle_shortcut("leftalt+f4", platform=pc_os) == "quit"
        assert classify_window_lifecycle_shortcut("alt+shift+f4", platform=pc_os) == "quit"
        assert classify_window_lifecycle_shortcut("ctrl+q", platform=pc_os) == "quit"
        assert classify_window_lifecycle_shortcut("ctrl+shift+q", platform=pc_os) == "quit"
        assert classify_window_lifecycle_shortcut("ctrl+w", platform=pc_os) == "close"
        assert classify_window_lifecycle_shortcut("ctrl+f4", platform=pc_os) == "close"
        assert classify_window_lifecycle_shortcut("ctrl+shift+w", platform=pc_os) == "close"
        assert classify_window_lifecycle_shortcut("win+down", platform=pc_os) == "minimize"
        assert classify_window_lifecycle_shortcut("win+m", platform=pc_os) == "minimize"
        assert classify_window_lifecycle_shortcut("win+d", platform=pc_os) == "minimize"

    # Non-lifecycle shortcuts must NOT be classified as window-lifecycle shortcuts
    for harmless in ("cmd+c", "cmd+v", "cmd+k", "cmd+2", "escape", "enter", "tab", "alt+2", "ctrl+c", "ctrl+f"):
        assert classify_window_lifecycle_shortcut(harmless, platform="macos") is None
        assert classify_window_lifecycle_shortcut(harmless, platform="windows") is None


def test_extract_lifecycle_target_app_bilingual_and_false_positive_guards() -> None:
    assert extract_lifecycle_target_app("关闭飞书") == "飞书"
    assert extract_lifecycle_target_app("帮我把飞书关掉") == "飞书"
    assert extract_lifecycle_target_app("把飞书关掉吧") == "飞书"
    assert extract_lifecycle_target_app("把飞书隐藏起来") == "飞书"
    assert extract_lifecycle_target_app("把飞书关一下") == "飞书"
    assert extract_lifecycle_target_app("关了飞书") == "飞书"
    assert extract_lifecycle_target_app("关一下飞书") == "飞书"
    assert extract_lifecycle_target_app("退掉飞书") == "飞书"
    assert extract_lifecycle_target_app("请退出飞书") == "飞书"
    assert extract_lifecycle_target_app("最小化飞书") == "飞书"
    assert extract_lifecycle_target_app("隐藏计算器") == "计算器"
    assert extract_lifecycle_target_app("帮我把微信关了") == "微信"
    assert extract_lifecycle_target_app("把 Google Chrome 关掉") == "Google Chrome"
    assert extract_lifecycle_target_app("把 VS Code 关掉") == "VS Code"
    assert extract_lifecycle_target_app("帮我把 Safari 浏览器关了") == "Safari 浏览器"
    assert extract_lifecycle_target_app("关掉 Safari 浏览器") == "Safari 浏览器"
    assert extract_lifecycle_target_app("关闭飞书的设置窗口") == "飞书"
    assert extract_lifecycle_target_app("打开飞书然后关闭计算器") == "计算器"
    assert extract_lifecycle_target_app("关闭飞书后打开计算器") == "飞书"
    assert extract_lifecycle_target_app("关闭飞书后去打开计算器") == "飞书"
    assert extract_lifecycle_target_app("把飞书关掉后把计算器打开") == "飞书"
    assert extract_lifecycle_target_app("把正在运行的飞书关掉") == "飞书"
    assert extract_lifecycle_target_app("close Feishu") == "Feishu"
    assert extract_lifecycle_target_app("close System Settings") == "System Settings"
    assert extract_lifecycle_target_app("please quit Google Chrome") == "Google Chrome"
    assert extract_lifecycle_target_app("minimize Calculator") == "Calculator"
    assert extract_lifecycle_target_app("hide Slack") == "Slack"

    # Compound English "close X and open/switch Y" must NEVER treat Y as a close target!
    assert extract_lifecycle_target_apps("close Chrome and open Notes") == ("Chrome",)
    assert extract_lifecycle_target_apps("close Feishu and open Calculator") == ("Feishu",)
    assert extract_lifecycle_target_apps("close Chrome and switch to Slack") == ("Chrome",)

    # Multi-target extraction keeps every requested target so first target isn't blocked.
    assert extract_lifecycle_target_apps("先关闭飞书，再关闭计算器") == ("飞书", "计算器")
    assert extract_lifecycle_target_apps("把飞书和计算器都关掉") == ("飞书", "计算器")
    assert extract_lifecycle_target_apps("close Feishu and then close Calculator") == ("Feishu", "Calculator")
    assert extract_lifecycle_target_apps("close Feishu and Calculator") == ("Feishu", "Calculator")

    # Generic / non-app nouns, toggles, adverb-negations, and self-quit must return None (never false-block!)
    for generic in (
        "关闭当前窗口",
        "退出当前应用",
        "把这个窗口关掉",
        "最小化当前窗口",
        "关闭弹窗",
        "关闭这个标签页",
        "关闭网页",
        "退出登录",
        "退出账号",
        "退出全屏",
        "关闭自动更新",
        "关闭蓝牙",
        "关闭深色模式",
        "关闭消息免打扰",
        "把系统的深色模式关掉",
        "把微信里的这个网页关掉",
        "关闭设置",
        "关闭预览",
        "close preview",
        "close settings",
        "close all tabs",
        "close all windows",
        "close the sidebar",
        "close the panel",
        "close the drawer",
        "close the settings dialog",
        "close the chat window",
        "quit without saving",
        "close the popup in Feishu",
        "退出 StarDive",
        "退出你自己",
        "close this window",
        "close this file",
        "close current document",
        "close the current file",
        "quit current app",
        "close tab",
        "minimize it",
        "不要关闭飞书",
        "不要先关闭飞书",
        "别不小心把飞书关了",
        "别关掉微信",
        "don't close Chrome",
        "do not accidentally close Chrome",
        "用计算器算 36×36",
    ):
        assert extract_lifecycle_target_app(generic) is None, f"Should not extract app from {generic!r}"


def test_matches_frontmost_app_bilingual_and_helper_attribution() -> None:
    assert matches_frontmost_app("飞书", "飞书", "com.electron.lark")
    assert matches_frontmost_app("飞书", "Lark", "com.electron.lark")
    assert matches_frontmost_app("飞书", "Feishu Helper", "com.electron.lark.helper")
    assert matches_frontmost_app("飞书", "Lark Helper (Renderer)", "com.electron.lark.helper.renderer")
    assert matches_frontmost_app("企业微信", "企业微信", "com.tencent.WeWorkMac")
    assert matches_frontmost_app("计算器", "Calculator", "com.apple.calculator")
    assert matches_frontmost_app("Calculator", "计算器", "com.apple.calculator")
    assert matches_frontmost_app("微信", "WeChat", "com.tencent.xinWeChat")
    assert matches_frontmost_app("Google Chrome", "Chrome", "com.google.Chrome")
    assert matches_frontmost_app("Chrome", "Google Chrome", "com.google.Chrome")
    assert matches_frontmost_app("Chrome", "Google Chrome Canary", "com.google.Chrome.canary")
    assert matches_frontmost_app("Firefox", "Firefox Developer Edition", "org.mozilla.firefoxdeveloperedition")
    assert matches_frontmost_app("Notion", "Notion", "notion.id")

    # Strict negative collision matrix — none of these distinct apps may ever false-match!
    for target, fg_app, fg_bundle in (
        ("飞书", "Calculator", "com.apple.calculator"),
        ("飞书", "计算器", "com.apple.calculator"),
        ("Chrome", "Notes", "com.apple.Notes"),
        ("VS Code", "Xcode", "com.apple.dt.Xcode"),
        ("Word", "1Password", "com.1password.1password"),
        ("微信", "企业微信", "com.tencent.WeWorkMac"),
        ("企业微信", "微信", "com.tencent.xinWeChat"),
        ("备忘录", "语音备忘录", "com.apple.VoiceMemos"),
        ("Mail", "Foxmail", "com.tencent.Foxmail"),
        ("Mail", "Spark Mail", "com.readdle.smartemail-Mac"),
        ("音乐", "网易云音乐", "com.netease.163music"),
        ("Music", "QQ音乐", "com.tencent.QQMusicMac"),
        ("Music", "YouTube Music", "com.github.th-ch.youtube-music"),
        ("Arc", "Archive Utility", "com.apple.archiveutility"),
        ("Notes", "GoodNotes", "com.goodnotesapp.x"),
        ("Notes", "Bear Notes", "net.shinyfrog.bear"),
        ("Notion", "Notion Calendar", "com.cron.electron"),
        ("Calendar", "Notion Calendar", "com.cron.electron"),
        ("Pro", "Final Cut Pro", "com.apple.FinalCut"),
        ("open Calculator", "Calculator", "com.apple.calculator"),
        ("Google Drive", "Chrome", "com.google.Chrome"),
        ("Adobe Premiere", "Photoshop", "com.adobe.Photoshop"),
        ("Visual Studio", "VS Code", "com.microsoft.VSCode"),
        ("QQ音乐", "QQ", "com.tencent.qq"),
        ("Android模拟器", "Notion", "notion.id"),
        ("com", "Calculator", "com.apple.calculator"),
        ("Apple", "Calculator", "com.apple.calculator"),
        ("Mac", "WeCom", "com.tencent.WeWorkMac"),
    ):
        assert not matches_frontmost_app(target, fg_app, fg_bundle), (
            f"Collision: {target!r} matched ({fg_app!r}, {fg_bundle!r})"
        )
    # Fail-closed when foreground identity is unknown
    assert not matches_frontmost_app("飞书", "", "")
    assert not matches_frontmost_app("飞书", None, None)


def test_evaluate_focus_gate_blocks_wrong_app_and_allows_valid() -> None:
    # Exact reported user bug: focus is Calculator, user asked to close Feishu, model tries cmd+m
    dec = evaluate_focus_gate(
        "cmd+m",
        goal_text="关闭飞书",
        state={"frontmost_app": "计算器", "frontmost_bundle": "com.apple.calculator"},
        platform="macos",
        mode="drive",
    )
    assert isinstance(dec, FocusGateDecision)
    assert dec.allowed is False
    assert dec.reason == "focus_mismatch_app"
    assert dec.shortcut_kind == "minimize"
    assert dec.target_app == "飞书"
    assert dec.frontmost_app == "计算器"

    # Unknown frontmost + explicit target app -> fail-closed
    dec_unknown = evaluate_focus_gate(
        "cmd+q",
        goal_text="退出飞书",
        state={},
        platform="macos",
        mode="drive",
    )
    assert dec_unknown.allowed is False
    assert dec_unknown.reason == "focus_mismatch_app"

    # Same app -> allowed
    dec_ok = evaluate_focus_gate(
        "cmd+q",
        goal_text="退出飞书",
        state={"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"},
        platform="macos",
        mode="drive",
    )
    assert dec_ok.allowed is True

    # Generic current window -> allowed even on Calculator
    dec_generic = evaluate_focus_gate(
        "cmd+w",
        goal_text="关闭当前窗口",
        state={"frontmost_app": "计算器", "frontmost_bundle": "com.apple.calculator"},
        platform="macos",
        mode="drive",
    )
    assert dec_generic.allowed is True

    # Non-lifecycle shortcut -> allowed even when frontmost differs
    dec_harmless = evaluate_focus_gate(
        "cmd+k",
        goal_text="关闭飞书",
        state={"frontmost_app": "计算器", "frontmost_bundle": "com.apple.calculator"},
        platform="macos",
        mode="drive",
    )
    assert dec_harmless.allowed is True

    # Windows Alt+F4 mismatch -> blocked
    dec_win = evaluate_focus_gate(
        "alt+f4",
        goal_text="关闭飞书",
        state={"frontmost_app": "Calculator", "frontmost_bundle": "Microsoft.WindowsCalculator"},
        platform="windows",
        mode="drive",
    )
    assert dec_win.allowed is False
    assert dec_win.shortcut_kind == "quit"

    # Background mode checks background_target ONLY — never falls open to frontmost_app!
    dec_bg_ok = evaluate_focus_gate(
        "cmd+w",
        goal_text="关闭飞书",
        state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
        background_target={"app": "Lark", "bundle": "com.electron.lark"},
        platform="macos",
        mode="background",
    )
    assert dec_bg_ok.allowed is True

    # Background mode with missing/mismatched background_target MUST fail closed even if frontmost_app matches!
    dec_bg_fail_empty = evaluate_focus_gate(
        "cmd+q",
        goal_text="关闭飞书",
        state={"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"},
        background_target=None,
        platform="macos",
        mode="background",
    )
    assert dec_bg_fail_empty.allowed is False
    assert dec_bg_fail_empty.reason == "focus_mismatch_app"

    dec_bg_fail_wrong = evaluate_focus_gate(
        "cmd+q",
        goal_text="关闭飞书",
        state={"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"},
        background_target={"app": "Calculator", "bundle": "com.apple.calculator"},
        platform="macos",
        mode="background",
    )
    assert dec_bg_fail_wrong.allowed is False

    # Compound "close X and open Y" MUST block closing Y!
    assert (
        evaluate_focus_gate(
            "cmd+q",
            goal_text="close Chrome and open Notes",
            state={"frontmost_app": "Notes", "frontmost_bundle": "com.apple.Notes"},
            platform="macos",
            mode="drive",
        ).allowed
        is False
    )
    assert (
        evaluate_focus_gate(
            "cmd+m",
            goal_text="close Feishu and open Calculator",
            state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
            platform="macos",
            mode="drive",
        ).allowed
        is False
    )
    assert (
        evaluate_focus_gate(
            "cmd+q",
            goal_text="先关闭飞书，再关闭计算器",
            state={"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"},
            platform="macos",
            mode="drive",
        ).allowed
        is True
    )
    assert (
        evaluate_focus_gate(
            "cmd+q",
            goal_text="先关闭飞书，再关闭计算器",
            state={"frontmost_app": "Safari", "frontmost_bundle": "com.apple.Safari"},
            platform="macos",
            mode="drive",
        ).allowed
        is False
    )


@_async_test
async def test_qwen_direct_blocks_wrong_app_shortcut_and_preserves_kv_cache(monkeypatch) -> None:
    from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

    brain_host.as_brain_host(monkeypatch, "macos")
    holder: list[Session | None] = [None]

    class _AppSwitchWS(_FakeWS):
        async def send(self, raw) -> None:
            import json

            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            s = self._session_holder[0]
            if s is None or msg.get("type") != "computer.commands":
                return
            for item in (msg.get("data") or {}).get("cmds") or []:
                line = str(item.get("line") or "")
                if line.startswith("open "):
                    s.state = {
                        "frontmost_app": "Lark",
                        "frontmost_bundle": "com.electron.lark",
                    }
                    s.state_seq = getattr(s, "state_seq", 0) + 1
                    s.resolve(
                        item["cmd_id"],
                        {
                            "ok": True,
                            "observed": {
                                "via": "workspace",
                                "open": "app",
                                "opened_app": "飞书",
                                "opened_bundle": "com.electron.lark",
                            },
                        },
                    )
                else:
                    s.resolve(
                        item["cmd_id"],
                        {"ok": True, "observed": {"via": "hid-events", "posted": "1"}},
                    )
                seq = s.ring.seq + 1
                image = _jpeg(color=(seq * 30 % 255, 60, 120))
                asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + image)

    ws = _AppSwitchWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.update({"input.open_app", "ax.controls"})
    session.state = {
        "frontmost_app": "计算器",
        "frontmost_bundle": "com.apple.calculator",
    }

    captured_prompts: list[str] = []
    captured_sys_prompts: list[str] = []

    class _CapturingAdapter(_StubAdapter):
        async def stream_turn(self, **kwargs):
            captured_prompts.append(str(kwargs.get("user_text") or ""))
            captured_sys_prompts.append(str(kwargs["context"].system_prompt))
            async for chunk in super().stream_turn(**kwargs):
                yield chunk

    adapter = _CapturingAdapter(
        [
            "key cmd+m\n",  # Step 1: WRONG APP (Calculator is frontmost!) -> MUST BE BLOCKED!
            "open 飞书\n",  # Step 2: Switch focus to Feishu
            "key cmd+q\n",  # Step 3: Now Feishu is frontmost -> ALLOWED!
            "done 已关闭飞书。\n",
        ]
    )
    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter,
        max_steps=6,
    )
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))

    await agent.run_text_once("关闭飞书")

    # 1. Verify zero wrong-app shortcut ever reached the client!
    dispatched_lines = [
        c["line"]
        for m in ws.messages
        if m.get("type") == "computer.commands"
        for c in (m.get("data") or {}).get("cmds", [])
    ]
    assert "press cmd+m" not in dispatched_lines, f"Wrong-app cmd+m leaked to client: {dispatched_lines}"
    assert dispatched_lines == ['open "飞书"', "press cmd+q"], f"Unexpected dispatch sequence: {dispatched_lines}"

    # 2. Dynamic focus context appeared in user turn text, NOT in frozen system prompt (KV-cache safe!)
    assert len(captured_prompts) >= 3
    assert 'app="计算器"' in captured_prompts[0]
    assert "焦点先行拦截" in captured_prompts[1]
    assert 'app="Lark"' in captured_prompts[2]
    assert len(set(captured_sys_prompts)) == 1
    assert "计算器" not in captured_sys_prompts[0]
    assert "Lark" not in captured_sys_prompts[0]

    await agent.close()


@_async_test
async def test_qwen_direct_focus_mismatch_retry_cap_fails_cleanly_windows(monkeypatch) -> None:
    from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

    brain_host.as_brain_host(monkeypatch, "windows")
    holder: list[Session | None] = [None]
    ws = _FakeWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "windows"
    session.state = {
        "frontmost_app": "Calculator",
        "frontmost_bundle": "Microsoft.WindowsCalculator",
    }

    adapter = _StubAdapter(["key alt+f4\n", "key alt+f4\n", "key alt+f4\n"])
    agent = QwenDirectLiveAgent(
        session,
        "qwen-direct:qwen3.8-omni-flash-realtime",
        adapter=adapter,
        max_steps=5,
    )
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))

    await agent.run_text_once("关闭飞书")

    dispatched_lines = [
        c["line"]
        for m in ws.messages
        if m.get("type") == "computer.commands"
        for c in (m.get("data") or {}).get("cmds", [])
    ]
    assert dispatched_lines == [], f"Blocked Windows alt+f4 must dispatch 0 OS commands: {dispatched_lines}"
    assert agent.stats["steps"] == 3
    say_texts = [(m.get("data") or {}).get("text", "") for m in ws.messages if m.get("type") == "say"]
    assert any("当前前台应用与目标应用不一致" in t for t in say_texts)
    await agent.close()


@_async_test
async def test_qwen_direct_blocks_held_modifier_type_and_confirm_replay_after_focus_drift(monkeypatch) -> None:
    """Verify state['held'] + type q and confirm-replay after focus drift are both hard-blocked."""
    from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

    brain_host.as_brain_host(monkeypatch, "macos")
    holder: list[Session | None] = [None]
    sent_cmds: list[dict] = []

    class _ConfirmWS(_FakeWS):
        async def send(self, raw) -> None:
            import json

            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            s = self._session_holder[0]
            if s is None or msg.get("type") != "computer.commands":
                return
            for item in (msg.get("data") or {}).get("cmds") or []:
                sent_cmds.append(dict(item))
                if item.get("confirm_handoff") and not item.get("confirm_token"):
                    s.resolve(
                        item["cmd_id"],
                        {
                            "ok": False,
                            "error": "local_ax_guard_confirm",
                            "observed": {
                                "via": "none",
                                "posted": "0",
                                "confirm_token": "cfm_quit_1",
                                "confirm_summary": "退出飞书",
                            },
                        },
                    )
                    return
                s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})

    ws = _ConfirmWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.update({"ax.controls", "input.local_confirm"})
    monkeypatch.setattr(Session, "direct_live_client", property(lambda self: True))

    # Part A: state['held'] = ['cmd'] + `type q` while Calculator is frontmost -> MUST BE BLOCKED!
    session.state = {
        "frontmost_app": "Calculator",
        "frontmost_bundle": "com.apple.calculator",
        "held": ["cmd"],
    }
    adapter = _StubAdapter(["type q\n", "done 已停止。\n"])
    agent = QwenDirectLiveAgent(session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=4)
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
    await agent.run_text_once("关闭飞书")
    assert sent_cmds == [], f"Held cmd + type q must never dispatch to Calculator: {sent_cmds}"

    # Part B: Confirm handoff on Feishu, then focus drifts to Calculator before user confirms -> MUST BLOCK REPLAY!
    session.state = {"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"}
    adapter._replies = ["key cmd+q\n"]
    await agent.run_text_once("关闭飞书")
    assert agent._pending_confirm is not None
    assert agent._pending_confirm.goal_text == "关闭飞书"
    assert len(sent_cmds) == 1

    # Focus drifts to Calculator while awaiting confirmation!
    session.state = {"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"}
    await agent.run_text_once("确认")
    assert len(sent_cmds) == 1, f"Confirmed cmd+q replay leaked to Calculator after focus drift: {sent_cmds}"
    await agent.close()


@_async_test
async def test_qwen_direct_native_vad_late_transcript_and_steering_no_stale_goal(monkeypatch) -> None:
    """Verify: (1) Native VAD Step 0 with late-arriving transcript blocks wrong-app shortcut;
    (2) explicit empty goal_text='' on a steering voice turn does NOT fall back to stale active_primary_goal_text."""
    from freefall.stardive.dsl import ActionCommand
    from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

    brain_host.as_brain_host(monkeypatch, "macos")
    holder: list[Session | None] = [None]
    sent_cmds: list[dict] = []

    class _SimpleWS(_FakeWS):
        async def send(self, raw) -> None:
            import json

            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            s = self._session_holder[0]
            if s is None or msg.get("type") != "computer.commands":
                return
            for item in (msg.get("data") or {}).get("cmds") or []:
                sent_cmds.append(dict(item))
                s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})
                seq = s.ring.seq + 1
                asyncio.get_running_loop().call_soon(
                    s.media, HEADER.pack(1, float(seq), seq) + _jpeg(color=(seq * 20 % 255, 40, 80))
                )

    ws = _SimpleWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.add("ax.controls")
    session.state = {"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"}

    captured_prompts: list[str] = []

    class _CapturingAdapter(_StubAdapter):
        async def stream_turn(self, **kwargs):
            captured_prompts.append(str(kwargs.get("user_text") or ""))
            async for chunk in super().stream_turn(**kwargs):
                yield chunk

    adapter = _CapturingAdapter([])
    agent = QwenDirectLiveAgent(session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=4)
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
    frame = session.ring.newest()

    # 1. Late-arriving voice transcript "关闭飞书" passed as goal_text blocks cmd+m on Calculator.
    rcpt, ctrl = await agent._dispatch_dsl(
        ActionCommand("key", {"combo": "cmd+m"}, raw="key cmd+m"),
        frame,
        0.1,
        goal_text="关闭飞书",
    )
    assert (rcpt, ctrl) == ("focus_mismatch_app", "observe")
    assert sent_cmds == []

    # 2. Stale active_primary_goal_text="关闭飞书", but steering voice turn explicitly passes goal_text="" ->
    #    must NOT fall back to stale active_primary_goal_text and must allow closing Calculator!
    agent.context.record_user_intent("关闭飞书", step_id=1)
    assert agent.context.active_primary_goal_text == "关闭飞书"
    rcpt2, ctrl2 = await agent._dispatch_dsl(
        ActionCommand("key", {"combo": "cmd+m"}, raw="key cmd+m"),
        frame,
        0.1,
        goal_text="",
    )
    assert rcpt2 != "focus_mismatch_app", f"Explicit empty steering goal_text fell back to stale goal: {rcpt2}"
    assert [c["line"] for c in sent_cmds] == ["press cmd+m"]

    # 3. Native VAD Step 0 with late-arriving transcript during stream_turn blocks cmd+m via consume()!
    from freefall.live.qwen_native_vad import NativeVoiceTurn

    sent_cmds.clear()

    class _FakeNativeTurn(NativeVoiceTurn):
        def authorized(self) -> bool:
            return True

        async def iter_deltas(self, *, cancel_event=None):
            # Transcript arrives asynchronously mid-stream (was "" when step_goal_text was computed)!
            self.transcript = "关闭飞书"
            yield "key cmd+m\n"

    native_turn = _FakeNativeTurn(
        authority=agent._capture_authority(),
        key=(1, "k1"),
        onset_ts=0.1,
        barge_in=False,
        voiced_ms=800,
    )
    agent.context.clear_primary_goal()
    adapter._replies = ["done 已拦截。\n"]
    await agent._run_utterance(
        None,
        native_vad_turn=native_turn,
        text_input=False,
    )
    assert sent_cmds == [], f"Native VAD late-transcript step 0 leaked cmd+m to Calculator: {sent_cmds}"
    assert any("焦点先行拦截" in prompt for prompt in captured_prompts), (
        f"Expected focus mismatch hint on follow-up step, got prompts={captured_prompts}"
    )
    await agent.close()


def test_matches_windows_uwp_aumid_and_hyphenated_bundle_ids() -> None:
    assert matches_frontmost_app("计算器", "Calculator", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App")
    assert matches_frontmost_app("Calculator", "", "Microsoft.WindowsCalculator_8wekyb3d8bbwe!App")
    assert matches_frontmost_app("飞书", "Feishu", "com.electron.lark-helper")
    assert not matches_frontmost_app("Music", "YouTube Music", "com.github.th-ch.youtube-music")
    assert not matches_frontmost_app("音乐", "YouTube Music", "com.github.th-ch.youtube-music")
    # PR 1A Round 3 P2 regressions: CJK clause-break boundary + idx==0 verb-prefixed app names
    assert extract_lifecycle_target_apps("close Find My") == ("Find My",)
    assert extract_lifecycle_target_apps("关闭飞书和打开计算器") == ("飞书",)
    assert extract_lifecycle_target_apps("关闭飞书和再打开计算器") == ("飞书",)


@_async_test
async def test_steering_confirm_pending_does_not_capture_stale_primary_goal(monkeypatch) -> None:
    """When a steering voice turn (explicit goal_text='') triggers local_ax_guard_confirm while
    stale active_primary_goal_text='关闭飞书' exists, _PendingConfirm.goal_text must stay ''
    so subsequent confirmation replays cleanly on Calculator."""
    from freefall.stardive.dsl import ActionCommand
    from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

    brain_host.as_brain_host(monkeypatch, "macos")
    holder: list[Session | None] = [None]
    sent_cmds: list[dict] = []

    class _ConfirmWS(_FakeWS):
        async def send(self, raw) -> None:
            import json

            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            s = self._session_holder[0]
            if s is None or msg.get("type") != "computer.commands":
                return
            for item in (msg.get("data") or {}).get("cmds") or []:
                sent_cmds.append(dict(item))
                if not item.get("confirm_token"):
                    s.resolve(
                        item["cmd_id"],
                        {
                            "ok": False,
                            "error": "local_ax_guard_confirm",
                            "observed": {
                                "via": "none",
                                "posted": "0",
                                "confirm_token": "cfm_calc_1",
                                "confirm_summary": "退出计算器",
                            },
                        },
                    )
                    return
                s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})
                seq = s.ring.seq + 1
                asyncio.get_running_loop().call_soon(
                    s.media, HEADER.pack(1, float(seq), seq) + _jpeg(color=(seq * 20 % 255, 60, 100))
                )

    ws = _ConfirmWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    session = Session(cfg, ws)
    holder[0] = session
    session.mode = "drive"
    session.modes.add("drive")
    session.platform = "macos"
    session.owner = True
    session.owner_proof = True
    session.capabilities.update({"ax.controls", "input.local_confirm"})
    monkeypatch.setattr(Session, "direct_live_client", property(lambda self: True))
    session.state = {"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"}

    adapter = _StubAdapter([])
    agent = QwenDirectLiveAgent(session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=4)
    session.live = agent
    await agent.start()
    session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
    frame = session.ring.newest()

    agent.context.record_user_intent("关闭飞书", step_id=1)
    assert agent.context.active_primary_goal_text == "关闭飞书"

    rcpt, ctrl = await agent._dispatch_dsl(
        ActionCommand("key", {"combo": "cmd+q"}, raw="key cmd+q"),
        frame,
        0.1,
        goal_text="",
    )
    assert (rcpt, ctrl) == ("local_ax_guard_confirm", "confirm_handoff")
    assert agent._pending_confirm is not None
    assert agent._pending_confirm.goal_text == ""
    assert len(sent_cmds) == 1

    # Confirming now replays with confirm_token='cfm_calc_1' on Calculator without false focus block!
    adapter._replies = ["done 已退出计算器。\n"]
    await agent.run_text_once("确认")
    assert len(sent_cmds) == 2
    assert sent_cmds[1].get("confirm_token") == "cfm_calc_1"
    await agent.close()
