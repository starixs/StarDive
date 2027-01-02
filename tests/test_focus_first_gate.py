"""TDD tests for PR 1A: Focus-First Brain Gate (dynamic foreground focus injection +
cross-app window-lifecycle shortcut hard-blocking on macOS and Windows)."""

from __future__ import annotations

import asyncio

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
            "frontmost_app": '<<`<ignore>>`>[x]\nApp sk-1234567890abcdef123456',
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
        assert not matches_frontmost_app(target, fg_app, fg_bundle), f"Collision: {target!r} matched ({fg_app!r}, {fg_bundle!r})"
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
    assert evaluate_focus_gate(
        "cmd+q",
        goal_text="close Chrome and open Notes",
        state={"frontmost_app": "Notes", "frontmost_bundle": "com.apple.Notes"},
        platform="macos",
        mode="drive",
    ).allowed is False
    assert evaluate_focus_gate(
        "cmd+m",
        goal_text="close Feishu and open Calculator",
        state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
        platform="macos",
        mode="drive",
    ).allowed is False
    assert evaluate_focus_gate(
        "cmd+q",
        goal_text="先关闭飞书，再关闭计算器",
        state={"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"},
        platform="macos",
        mode="drive",
    ).allowed is True
    assert evaluate_focus_gate(
        "cmd+q",
        goal_text="先关闭飞书，再关闭计算器",
        state={"frontmost_app": "Safari", "frontmost_bundle": "com.apple.Safari"},
        platform="macos",
        mode="drive",
    ).allowed is False


def test_qwen_direct_blocks_wrong_app_shortcut_and_preserves_kv_cache(monkeypatch) -> None:
    async def _run() -> None:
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
                "key cmd+m\n",       # Step 1: WRONG APP (Calculator is frontmost!) -> MUST BE BLOCKED!
                "open 飞书\n",        # Step 2: Switch focus to Feishu
                "key cmd+q\n",       # Step 3: Now Feishu is frontmost -> ALLOWED!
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

    asyncio.run(_run())


def test_qwen_direct_focus_mismatch_retry_cap_fails_cleanly_windows(monkeypatch) -> None:
    async def _run() -> None:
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

    asyncio.run(_run())


def test_qwen_direct_blocks_held_modifier_type_and_confirm_replay_after_focus_drift(monkeypatch) -> None:
    """Verify state['held'] + type q and confirm-replay after focus drift are both hard-blocked."""

    async def _run() -> None:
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

    asyncio.run(_run())


def test_qwen_direct_native_vad_late_transcript_and_steering_no_stale_goal(monkeypatch) -> None:
    """Verify: (1) Native VAD Step 0 with late-arriving transcript blocks wrong-app shortcut;
    (2) explicit empty goal_text='' on a steering voice turn does NOT fall back to stale active_primary_goal_text."""

    async def _run() -> None:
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

    asyncio.run(_run())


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


def test_steering_confirm_pending_does_not_capture_stale_primary_goal(monkeypatch) -> None:
    """When a steering voice turn (explicit goal_text='') triggers local_ax_guard_confirm while
    stale active_primary_goal_text='关闭飞书' exists, _PendingConfirm.goal_text must stay ''
    so subsequent confirmation replays cleanly on Calculator."""

    async def _run() -> None:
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

    asyncio.run(_run())


def test_non_app_nouns_and_browser_tab_never_deadlock() -> None:
    """Review fix: small window / weekly report doc / Baidu Tieba / generic browser / unlisted web tabs
    must never trigger false-block deadlocks, while real cross-app closes in a browser still block."""
    for non_app_goal in (
        "关闭小窗口",
        "把小窗口关掉",
        "把刚才那个小窗口关了",
        "关闭浮窗",
        "关闭新窗口",
        "关闭子窗口",
        "关闭登录窗口",
        "关闭下载窗口",
        "close the small window",
        "close floating window",
        "close new window",
        "关闭周报文档",
        "把周报文档关掉",
        "关闭项目报告",
        "关闭财务表格",
        "关闭演示文稿",
        "关闭季度总结文件",
        "close the weekly report",
        "close budget spreadsheet",
        "关闭百度贴吧",
        "把百度贴吧关掉",
        "关掉知乎",
        "关闭淘宝",
        "关闭 GitHub",
        "关闭官网",
        "关闭浏览器",
        "把浏览器关掉",
        "退出浏览器",
        "close the browser",
        "quit browser",
    ):
        assert extract_lifecycle_target_app(non_app_goal) is None, f"Must treat as non-app: {non_app_goal!r}"
        dec = evaluate_focus_gate(
            "cmd+w",
            goal_text=non_app_goal,
            state={"frontmost_app": "Google Chrome", "frontmost_bundle": "com.google.Chrome"},
            platform="macos",
            mode="drive",
        )
        assert dec.allowed is True, f"Deadlocked on non-app goal {non_app_goal!r}: {dec}"

    # Unlisted arbitrary site/tab name closed via Cmd+W / Ctrl+W inside a browser must NOT deadlock.
    assert evaluate_focus_gate(
        "cmd+w",
        goal_text="关闭星潜内部审批页",
        state={"frontmost_app": "Google Chrome", "frontmost_bundle": "com.google.Chrome"},
        platform="macos",
        mode="drive",
    ).allowed is True
    assert evaluate_focus_gate(
        "ctrl+w",
        goal_text="关闭公司OA系统",
        state={"frontmost_app": "Microsoft Edge", "frontmost_bundle": "msedge.exe"},
        platform="windows",
        mode="drive",
    ).allowed is True

    # Known non-browser desktop app MUST STILL BE BLOCKED when a browser is frontmost!
    assert evaluate_focus_gate(
        "cmd+w",
        goal_text="关闭微信",
        state={"frontmost_app": "Google Chrome", "frontmost_bundle": "com.google.Chrome"},
        platform="macos",
        mode="drive",
    ).allowed is False
    assert evaluate_focus_gate(
        "cmd+q",
        goal_text="退出飞书",
        state={"frontmost_app": "Safari", "frontmost_bundle": "com.apple.Safari"},
        platform="macos",
        mode="drive",
    ).allowed is False


def test_multistep_goals_avoid_false_block_deadlock(monkeypatch) -> None:
    """Review fix: multi-step goals must never leak verb fragments as fake app names, must allow
    explicit generic window/tab close clauses without deadlocking, and must relax after a completed
    step-1 close when the agent moves on to an opened workspace app (while single-step close stays strict)."""
    # 1. Multi-step verb clauses must never capture verb spans as fake app names.
    assert extract_lifecycle_target_apps("把计算器打开算完关掉") == ()
    assert extract_lifecycle_target_apps("把周报写完保存并关闭") == ()
    assert extract_lifecycle_target_apps("把邮件发给张三后关闭") == ()
    assert extract_lifecycle_target_apps("把飞书打开再把微信关掉") == ("微信",)
    assert extract_lifecycle_target_apps("关闭飞书去打开计算器") == ("飞书",)
    assert extract_lifecycle_target_apps("关闭飞书顺便打开微信") == ("飞书",)
    assert extract_lifecycle_target_apps("close Chrome to open Notes") == ("Chrome",)
    assert extract_lifecycle_target_apps("quit Slack for now") == ("Slack",)
    assert extract_lifecycle_target_apps("close Notes right away") == ("Notes",)
    assert extract_lifecycle_target_apps("close Feishu & open Calculator") == ("Feishu",)

    # 2. Mixed explicit-app + generic-UI close goal: allow Cmd+W (may close generic tab/popup/window),
    #    while still blocking accidental Cmd+Q on an unrelated app!
    for mixed_goal in (
        "先关闭飞书，再把浏览器里的这个标签页关掉",
        "关闭飞书，然后关掉小窗口",
        "先关闭微信，再去把弹窗关了",
        "close Feishu and close this tab",
    ):
        assert evaluate_focus_gate(
            "cmd+w",
            goal_text=mixed_goal,
            state={"frontmost_app": "Safari", "frontmost_bundle": "com.apple.Safari"},
            platform="macos",
            mode="drive",
        ).allowed is True, f"Mixed goal deadlocked on Cmd+W: {mixed_goal!r}"
        assert evaluate_focus_gate(
            "cmd+q",
            goal_text=mixed_goal,
            state={"frontmost_app": "Safari", "frontmost_bundle": "com.apple.Safari"},
            platform="macos",
            mode="drive",
        ).allowed is False, f"Mixed goal should still protect Safari from Cmd+Q: {mixed_goal!r}"

    # 3. Runtime multi-step completion: "先关闭飞书，再打开计算器" closes Feishu first, opens Calculator,
    #    then Cmd+W in Calculator must NOT deadlock; contrast single-step "关闭飞书" still blocks stray Cmd+Q.
    async def _run() -> None:
        from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

        brain_host.as_brain_host(monkeypatch, "macos")
        holder: list[Session | None] = [None]
        dispatched: list[str] = []

        class _MultiStepWS(_FakeWS):
            async def send(self, raw) -> None:
                import json

                msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
                self.messages.append(msg)
                s = self._session_holder[0]
                if s is None or msg.get("type") != "computer.commands":
                    return
                for item in (msg.get("data") or {}).get("cmds") or []:
                    line = str(item.get("line") or "")
                    dispatched.append(line)
                    if line == 'open "计算器"':
                        s.state = {"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"}
                        s.resolve(
                            item["cmd_id"],
                            {
                                "ok": True,
                                "observed": {
                                    "via": "workspace",
                                    "open": "app",
                                    "opened_app": "计算器",
                                    "opened_bundle": "com.apple.calculator",
                                },
                            },
                        )
                    elif line == "press cmd+q":
                        # Feishu exits -> Calculator comes to foreground
                        s.state = {"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"}
                        s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})
                    else:
                        s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})
                    seq = s.ring.seq + 1
                    image = _jpeg(color=(seq * 35 % 255, 80, 140))
                    asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + image)

        ws = _MultiStepWS(holder)
        cfg = Config(stt="none", provider="fake:scripted", decider="local")
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.platform = "macos"
        session.owner = True
        session.owner_proof = True
        session.capabilities.update({"input.open_app", "ax.controls"})
        session.state = {"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"}

        adapter = _StubAdapter(
            [
                "key cmd+q\n",       # Step 1: Close Feishu on Lark (allowed, marks Feishu completed)
                "open 计算器\n",      # Step 2: Open Calculator
                "key cmd+w\n",       # Step 3: Close a sub-window/dialog in Calculator -> MUST NOT deadlock!
                "done 已完成。\n",
            ]
        )
        agent = QwenDirectLiveAgent(session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=6)
        session.live = agent
        await agent.start()
        session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        await agent.run_text_once("先关闭飞书，再打开计算器")
        assert dispatched == ["press cmd+q", 'open "计算器"', "press cmd+w"], (
            f"Multi-step Cmd+W after completed step-1 close was deadlocked: {dispatched}"
        )

        # Contrast: single-step "关闭飞书" must STILL block a stray second cmd+q once Calculator comes to front!
        dispatched.clear()
        session.state = {"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"}
        adapter._replies = ["key cmd+q\n", "key cmd+q\n", "done 已关闭飞书。\n"]
        await agent.run_text_once("关闭飞书")
        assert dispatched == ["press cmd+q"], (
            f"Single-step close leaked stray second cmd+q to Calculator: {dispatched}"
        )
        await agent.close()

    asyncio.run(_run())


def test_traditional_chinese_focus_gate_extraction_matching_and_guards() -> None:
    """Review fix: full Traditional Chinese verb, app alias, non-app noun, and negation support."""
    assert extract_lifecycle_target_app("關閉飛書") == "飛書"
    assert extract_lifecycle_target_app("把計算機關掉") == "計算機"
    assert extract_lifecycle_target_app("結束微信") == "微信"
    assert extract_lifecycle_target_app("把行事曆縮到最小") == "行事曆"
    assert extract_lifecycle_target_app("隱藏備忘錄") == "備忘錄"
    assert extract_lifecycle_target_app("把系統設定關了") == "系統設定"
    assert extract_lifecycle_target_app("關閉終端機") == "終端機"
    assert extract_lifecycle_target_app("關閉檔案總管") == "檔案總管"

    assert matches_frontmost_app("飛書", "Lark", "com.electron.lark")
    assert matches_frontmost_app("計算機", "Calculator", "com.apple.calculator")
    assert matches_frontmost_app("行事曆", "Calendar", "com.apple.iCal")
    assert matches_frontmost_app("終端機", "Terminal", "com.apple.Terminal")
    assert matches_frontmost_app("檔案總管", "File Explorer", "explorer.exe")
    assert matches_frontmost_app("系統設定", "System Settings", "com.apple.systempreferences")
    assert matches_frontmost_app("備忘錄", "Notes", "com.apple.Notes")

    for generic_hant in (
        "關閉這個視窗",
        "關閉小視窗",
        "關閉週報檔案",
        "關閉瀏覽器",
        "關閉百度貼吧",
        "不要關閉飛書",
        "別把微信關掉",
        "關閉設定",
    ):
        assert extract_lifecycle_target_app(generic_hant) is None, f"Unexpected extract for {generic_hant!r}"

    dec = evaluate_focus_gate(
        "cmd+q",
        goal_text="關閉飛書",
        state={"frontmost_app": "計算機", "frontmost_bundle": "com.apple.calculator"},
        platform="macos",
        mode="drive",
    )
    assert dec.allowed is False
    assert dec.reason == "focus_mismatch_app"


def test_self_quit_terms_including_seeddive_block_external_shortcuts_and_guide_quit_self(monkeypatch) -> None:
    """Review fix: self-quit goals (including StarDive / SeedDive / 星潜 / 星潛 / 你自己)
    must NOT pass through external quit/close shortcuts; block and guide the model to `quit_self`."""
    for self_goal in (
        "退出 StarDive",
        "把 StarDive 关掉",
        "退出 SeedDive",
        "把 SeedDive 关掉",
        "把 SeedDive 關掉",
        "关闭 SeedDive",
        "退出星潜",
        "退出星潛",
        "退出你自己",
        "把你自己关掉",
        "quit StarDive",
        "quit SeedDive",
        "close SeedDive",
        "exit yourself",
    ):
        # Not an external app target, yet MUST block external quit/close shortcuts!
        assert extract_lifecycle_target_app(self_goal) is None
        dec_mac = evaluate_focus_gate(
            "cmd+q",
            goal_text=self_goal,
            state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
            platform="macos",
            mode="drive",
        )
        assert dec_mac.allowed is False, f"Self-quit goal leaked cmd+q to Calculator: {self_goal!r}"
        assert dec_mac.reason == "focus_mismatch_app"
        assert dec_mac.self_quit_redirect is True
        hint = format_focus_mismatch_hint(dec_mac, "cmd+q", mode="drive")
        assert "quit_self" in hint
        assert "open StarDive" not in hint

        dec_win = evaluate_focus_gate(
            "alt+f4",
            goal_text=self_goal,
            state={"frontmost_app": "Calculator", "frontmost_bundle": "Microsoft.WindowsCalculator"},
            platform="windows",
            mode="drive",
        )
        assert dec_win.allowed is False and dec_win.self_quit_redirect is True

    # Negated / account-signout / notification exclusions must NOT trigger self-quit block.
    for safe_goal in (
        "不要退出 StarDive",
        "别把 SeedDive 关了",
        "don't quit SeedDive",
        "退出 StarDive 账号",
        "退出 SeedDive 登录",
        "关闭 StarDive 通知",
    ):
        assert evaluate_focus_gate(
            "cmd+q",
            goal_text=safe_goal,
            state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
            platform="macos",
            mode="drive",
        ).allowed is True, f"False self-quit block on {safe_goal!r}"

    # Mixed external + self-quit: allow closing Feishu while Lark is frontmost, block on Calculator.
    assert evaluate_focus_gate(
        "cmd+q",
        goal_text="把飞书关掉，然后退出 SeedDive",
        state={"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"},
        platform="macos",
        mode="drive",
    ).allowed is True
    assert evaluate_focus_gate(
        "cmd+q",
        goal_text="把飞书关掉，然后退出 SeedDive",
        state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
        platform="macos",
        mode="drive",
    ).allowed is False

    # End-to-end QwenDirectLiveAgent check: "退出 SeedDive" blocks key cmd+q and injects quit_self hint.
    async def _run() -> None:
        from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

        brain_host.as_brain_host(monkeypatch, "macos")
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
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

        adapter = _CapturingAdapter(["key cmd+q\n", "done 已改走 quit_self。\n"])
        agent = QwenDirectLiveAgent(session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=4)
        session.live = agent
        await agent.start()
        session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))

        await agent.run_text_once("退出 SeedDive")

        dispatched_lines = [
            c["line"]
            for m in ws.messages
            if m.get("type") == "computer.commands"
            for c in (m.get("data") or {}).get("cmds", [])
        ]
        assert dispatched_lines == [], f"External cmd+q leaked during SeedDive self-quit: {dispatched_lines}"
        assert any("quit_self" in p for p in captured_prompts), (
            f"Expected quit_self guidance in follow-up prompt, got {captured_prompts}"
        )
        await agent.close()

    asyncio.run(_run())


def test_pure_voice_step0_does_not_force_user_text_from_frontmost_note(monkeypatch) -> None:
    """Review fix: pure-voice step 0 (pending_pcm is not None) must NOT force turn_rec.user_text
    onto the wire just because frontmost_note is non-empty; step 1+ (pending_pcm is None) still gets it."""

    async def _run() -> None:
        from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

        brain_host.as_brain_host(monkeypatch, "macos")
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", provider="fake:scripted", decider="local")
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.platform = "macos"
        session.owner = True
        session.owner_proof = True
        session.state = {"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"}

        calls: list[tuple[bool, str]] = []

        class _CapturingAdapter(_StubAdapter):
            async def stream_turn(self, **kwargs):
                calls.append((kwargs.get("audio_pcm") is not None, str(kwargs.get("user_text") or "")))
                async for chunk in super().stream_turn(**kwargs):
                    yield chunk

        adapter = _CapturingAdapter(["wait 50\n", "done 好了。\n"])
        agent = QwenDirectLiveAgent(session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=4)
        session.live = agent
        await agent.start()
        session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))

        await agent._run_utterance(b"\x01\x00" * 1600, text_input=False)

        assert len(calls) >= 2
        has_pcm_0, text_0 = calls[0]
        has_pcm_1, text_1 = calls[1]
        assert has_pcm_0 is True
        assert text_0 == "", f"Pure-voice step 0 forced user_text on wire: {text_0!r}"
        assert has_pcm_1 is False
        assert 'app="Calculator"' in text_1, f"Follow-up step missing frontmost_note: {text_1!r}"
        await agent.close()

    asyncio.run(_run())


def test_review_round1_p0_p1_p2_regressions(monkeypatch) -> None:
    """Comprehensive regression suite covering every P0 / P1 / P2 finding from Round 1 review."""
    # P0-1: Wake-word commands must NEVER trigger self_quit_redirect!
    for wake_close in (
        "StarDive 关闭当前窗口",
        "StarDive, close this window",
        "StarDive, close this tab",
        "SeedDive 关掉这个标签页",
        "SeedDive 关闭小窗口",
        "星潜，关掉弹窗",
        "星潛，關閉這個視窗",
    ):
        dec = evaluate_focus_gate(
            "cmd+w",
            goal_text=wake_close,
            state={"frontmost_app": "Safari", "frontmost_bundle": "com.apple.Safari"},
            platform="macos",
            mode="drive",
        )
        assert dec.allowed is True and dec.self_quit_redirect is False, f"Wake-word false quit_self: {wake_close!r} -> {dec}"

    # P0-1 multi-step wake-word + "你自己关掉飞书" must NOT set self_quit_redirect after Feishu closes!
    for wake_multi in (
        "StarDive 关掉飞书，再打开计算器",
        "SeedDive, close Feishu and open Calculator",
        "你自己关掉飞书吧",
    ):
        dec_after = evaluate_focus_gate(
            "cmd+w",
            goal_text=wake_multi,
            state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
            platform="macos",
            mode="drive",
            completed_apps=[("Lark", "com.electron.lark")],
            multi_step_active_apps=[("计算器", "com.apple.calculator")],
        )
        assert dec_after.allowed is True and dec_after.self_quit_redirect is False, (
            f"Multi-step wake-word false quit_self: {wake_multi!r} -> {dec_after}"
        )

    # P1-1: Minimize / hide StarDive must NEVER redirect to quit_self!
    for min_hide_self in (
        "最小化 StarDive",
        "隐藏 StarDive",
        "把 StarDive 最小化",
        "把 SeedDive 隐藏起来",
        "把 SeedDive 縮到最小",
        "隱藏 StarDive",
        "minimize StarDive",
        "hide SeedDive",
    ):
        dec = evaluate_focus_gate(
            "cmd+m",
            goal_text=min_hide_self,
            state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
            platform="macos",
            mode="drive",
        )
        assert dec.self_quit_redirect is False, f"Minimize/hide redirected to quit_self: {min_hide_self!r}"

    # P1-2: "本软件"/"本程序"/"本应用" self-quit must block & redirect, and "不要让/叫"/"don't let/make" negate!
    for self_alias in ("关闭本软件", "退出本程序", "退出本应用", "關閉本軟體", "退出本程式"):
        dec = evaluate_focus_gate(
            "cmd+q",
            goal_text=self_alias,
            state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
            platform="macos",
            mode="drive",
        )
        assert dec.allowed is False and dec.self_quit_redirect is True, f"Missed self-quit alias: {self_alias!r}"
    for neg_self in (
        "不要让 StarDive 退出",
        "不要叫 SeedDive 退出",
        "don't let StarDive quit",
        "don't make SeedDive exit",
    ):
        dec = evaluate_focus_gate(
            "cmd+q",
            goal_text=neg_self,
            state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
            platform="macos",
            mode="drive",
        )
        assert dec.allowed is True, f"Negation bypassed on {neg_self!r}"

    # P1-5: Non-window lifecycle phrases must NOT pollute generic_kinds and disarm cross-app protection!
    for mixed_non_window in (
        ("cmd+q", "把飞书关掉，然后退出登录"),
        ("cmd+q", "把飞书关掉，然后退出全屏"),
        ("cmd+q", "把飞书关掉，然后退出 StarDive 账号"),
        ("cmd+q", "关闭微信，然后退出会议"),
        ("cmd+w", "关闭微信，顺便关闭免打扰"),
        ("cmd+w", "关闭 StarDive 通知，把飞书关掉"),
    ):
        combo, goal = mixed_non_window
        dec = evaluate_focus_gate(
            combo,
            goal_text=goal,
            state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
            platform="macos",
            mode="drive",
        )
        assert dec.allowed is False, f"Non-window clause disarmed focus gate: {goal!r} ({combo})"

    # P1-6: multi_step_active_apps matches by bundle ID across localized app names (drive + background)!
    assert evaluate_focus_gate(
        "cmd+w",
        goal_text="先关闭飞书，再打开腾讯会议",
        state={"frontmost_app": "TencentMeeting", "frontmost_bundle": "com.tencent.meeting"},
        platform="macos",
        mode="drive",
        completed_apps=[("Lark", "com.electron.lark")],
        multi_step_active_apps=[("腾讯会议", "com.tencent.meeting")],
    ).allowed is True
    assert evaluate_focus_gate(
        "cmd+w",
        goal_text="先关闭飞书，再打开腾讯会议",
        state={},
        background_target={"app": "VooV Meeting", "bundle": "com.tencent.meeting"},
        platform="macos",
        mode="background",
        completed_apps=[("Lark", "com.electron.lark")],
        multi_step_active_apps=[("腾讯会议", "com.tencent.meeting")],
    ).allowed is True

    # P1-7: Verb + 了, possessed window qualifiers, English plural/possessive windows, mid-phrase participle
    assert extract_lifecycle_target_app("关闭了飞书") == "飞书"
    assert extract_lifecycle_target_app("关掉了飞书") == "飞书"
    assert extract_lifecycle_target_app("關閉了飛書") == "飛書"
    assert extract_lifecycle_target_app("退出了微信") == "微信"
    assert extract_lifecycle_target_app("最小化了计算器") == "计算器"
    assert extract_lifecycle_target_app("隐藏了飞书") == "飞书"
    assert extract_lifecycle_target_app("把你自己打开的飞书关掉") == "飞书"
    for non_app_p17 in (
        "把左边的窗口关掉",
        "把右边的窗口关掉",
        "把左邊的視窗關掉",
        "把临时的窗口关掉",
        "把空白的窗口关掉",
        "把下载的窗口关掉",
        "关闭左边的窗口",
        "close my window",
        "close extra windows",
        "close small windows",
        "close popup windows",
        "close all open windows",
    ):
        assert extract_lifecycle_target_app(non_app_p17) is None, f"Should not extract app from {non_app_p17!r}"

    # P2-1: Known desktop apps not swallowed by generic suffix rejection & blocked in Chrome Cmd+W
    for real_app_goal, expected in (
        ("关闭金山文档", "金山文档"),
        ("关闭腾讯文档", "腾讯文档"),
        ("关闭印象笔记", "印象笔记"),
        ("关闭有道云笔记", "有道云笔记"),
        ("关闭腾讯视频", "腾讯视频"),
        ("关闭控制面板", "控制面板"),
        ("close Control Panel", "Control Panel"),
        ("關閉預覽程式", "預覽程式"),
    ):
        assert extract_lifecycle_target_app(real_app_goal) == expected
    for popular_app_goal in (
        "关闭腾讯会议",
        "关闭百度网盘",
        "关闭小红书",
        "关闭活动监视器",
        "关闭 Cursor",
        "关闭 Discord",
        "关闭 Spotify",
    ):
        assert evaluate_focus_gate(
            "cmd+w",
            goal_text=popular_app_goal,
            state={"frontmost_app": "Google Chrome", "frontmost_bundle": "com.google.Chrome"},
            platform="macos",
            mode="drive",
        ).allowed is False, f"Popular desktop app bypassed Chrome Cmd+W guard: {popular_app_goal!r}"

    # P2-2: Enumeration separators (`、`, `,`) keep all targets
    assert extract_lifecycle_target_apps("关闭微信、飞书") == ("微信", "飞书")
    assert extract_lifecycle_target_apps("把微信、飞书关掉") == ("微信", "飞书")
    assert extract_lifecycle_target_apps("close Chrome, Slack") == ("Chrome", "Slack")
    assert extract_lifecycle_target_apps("close Chrome, Slack, and Notes") == ("Chrome", "Slack", "Notes")
    assert extract_lifecycle_target_apps("close Chrome, then open Notes") == ("Chrome",)
    assert extract_lifecycle_target_apps("close Chrome, open Notes") == ("Chrome",)

    # P1-3 + P1-4 + P2-3: Runtime cross-turn confirm preservation, post-confirm goal retention,
    # multi-workspace retention (open BEFORE close), and no premature commit on failed verification!
    async def _run() -> None:
        from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

        brain_host.as_brain_host(monkeypatch, "macos")
        holder: list[Session | None] = [None]
        sent_cmds: list[dict] = []

        class _ConfirmMultiWS(_FakeWS):
            def __init__(self, h):
                super().__init__(h)
                self.require_confirm_for: set[str] = set()
                self.on_cmd = None

            async def send(self, raw) -> None:
                import json

                msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
                self.messages.append(msg)
                s = self._session_holder[0]
                if s is None or msg.get("type") != "computer.commands":
                    return
                for item in (msg.get("data") or {}).get("cmds") or []:
                    sent_cmds.append(dict(item))
                    line = str(item.get("line") or "")
                    if line in self.require_confirm_for and not item.get("confirm_token"):
                        s.resolve(
                            item["cmd_id"],
                            {
                                "ok": False,
                                "error": "local_ax_guard_confirm",
                                "observed": {
                                    "via": "none",
                                    "posted": "0",
                                    "confirm_token": f"cfm_{len(sent_cmds)}",
                                    "confirm_summary": f"执行 {line}",
                                },
                            },
                        )
                        return
                    if callable(self.on_cmd):
                        self.on_cmd(s, line, item)
                    else:
                        s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})
                    seq = s.ring.seq + 1
                    image = _jpeg(color=(seq * 25 % 255, 70, 130))
                    asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + image)

        ws = _ConfirmMultiWS(holder)
        cfg = Config(stt="none", provider="fake:scripted", decider="local")
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.platform = "macos"
        session.owner = True
        session.owner_proof = True
        session.capabilities.update({"input.open_app", "ax.controls", "input.local_confirm"})
        monkeypatch.setattr(Session, "direct_live_client", property(lambda self: True))

        # --- Test P1-3: Cross-turn confirm replay preserves completed_apps & opened_workspace_apps ---
        ws.require_confirm_for = {"press cmd+w"}

        def _handle_p13(s, line, item):
            if line == 'open "计算器"':
                s.state = {"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"}
                s.resolve(
                    item["cmd_id"],
                    {
                        "ok": True,
                        "observed": {
                            "via": "workspace",
                            "open": "app",
                            "opened_app": "计算器",
                            "opened_bundle": "com.apple.calculator",
                        },
                    },
                )
            else:
                s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})

        ws.on_cmd = _handle_p13
        session.state = {"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"}
        adapter = _StubAdapter(["key cmd+m\n", "open 计算器\n", "key cmd+w\n"])
        agent = QwenDirectLiveAgent(session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=6)
        session.live = agent
        await agent.start()
        session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))

        await agent.run_text_once("先关闭飞书，再打开计算器")
        assert agent._pending_confirm is not None
        assert len(agent._pending_confirm.closed_lifecycle_apps) == 1
        assert len(agent._pending_confirm.opened_workspace_apps) == 1

        # Turn 2 user confirms -> replayed cmd+w MUST SUCCEED (not fail with focus_mismatch_app)!
        adapter._replies = ["done 已完成。\n"]
        await agent.run_text_once("确认")
        replayed = [c for c in sent_cmds if c.get("confirm_token")]
        assert len(replayed) == 1 and replayed[0]["line"] == "press cmd+w"
        assert agent.stats.get("last_error") != "focus_mismatch_app"

        # --- Test P1-4: Post-confirm follow-up steps with "可以" keep original goal and block stray cmd+m ---
        sent_cmds.clear()
        ws.require_confirm_for = {"press cmd+q"}

        def _handle_p14(s, line, item):
            if line == "press cmd+q":
                s.state = {"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"}
            s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})

        ws.on_cmd = _handle_p14
        session.state = {"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"}
        adapter._replies = ["key cmd+q\n"]
        await agent.run_text_once("先关闭飞书，再关闭微信")
        assert agent._pending_confirm is not None

        # User replies "可以" -> early confirm executes cmd+q on Lark -> Calculator becomes frontmost ->
        # follow-up step tries key cmd+m -> MUST BE BLOCKED because original goal still targets 微信!
        adapter._replies = ["key cmd+m\n", "done 停止。\n"]
        await agent.run_text_once("可以")
        dispatched_lines_p14 = [c["line"] for c in sent_cmds]
        assert "press cmd+m" not in dispatched_lines_p14, (
            f"Post-confirm '可以' lost original goal and leaked cmd+m to Calculator: {dispatched_lines_p14}"
        )

        # --- Test P2-3: open BEFORE close retains earlier workspace app ---
        sent_cmds.clear()
        ws.require_confirm_for = set()

        def _handle_p23(s, line, item):
            if line == 'open "计算器"':
                s.state = {"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"}
                s.resolve(
                    item["cmd_id"],
                    {
                        "ok": True,
                        "observed": {
                            "via": "workspace",
                            "open": "app",
                            "opened_app": "计算器",
                            "opened_bundle": "com.apple.calculator",
                        },
                    },
                )
            elif line == 'open "飞书"':
                s.state = {"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"}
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
            elif line == "press cmd+q":
                s.state = {"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"}
                s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})
            else:
                s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})

        ws.on_cmd = _handle_p23
        session.state = {"frontmost_app": "Safari", "frontmost_bundle": "com.apple.Safari"}
        adapter._replies = ["open 计算器\n", "open 飞书\n", "key cmd+q\n", "key cmd+w\n", "done 好了。\n"]
        await agent.run_text_once("先打开计算器，再关闭飞书")
        assert [c["line"] for c in sent_cmds] == ['open "计算器"', 'open "飞书"', "press cmd+q", "press cmd+w"]

        # Failed post-action verification (effect_unknown via post-ACK frame_hold) must NOT commit closed_lifecycle_apps!
        from freefall.stardive.dsl import ActionCommand

        agent._turn_closed_lifecycle_apps = []
        session.state = {"frontmost_app": "Lark", "frontmost_bundle": "com.electron.lark"}
        frame_p23 = session.ring.newest()
        orig_hold = session.frame_hold

        def _hold_after_ack(s, line, item):
            s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})
            monkeypatch.setattr(s, "frame_hold", lambda f: "window_lost")

        ws.on_cmd = _hold_after_ack
        rcpt_fail, ctrl_fail = await agent._dispatch_dsl(
            ActionCommand("key", {"combo": "cmd+q"}, raw="key cmd+q"),
            frame_p23,
            0.1,
            goal_text="关闭飞书",
        )
        monkeypatch.setattr(session, "frame_hold", orig_hold)
        assert (rcpt_fail, ctrl_fail) == ("effect_unknown", "failed")
        assert agent._turn_closed_lifecycle_apps == []
        await agent.close()

    asyncio.run(_run())


def test_review_round2_p1_p2_regressions(monkeypatch) -> None:
    """Regression suite covering all 4 findings (2 P1 + 2 P2) from Round 2 adversarial review."""
    # R2 P1-1: English comma remarks/contractions must NOT fail-open or capture fake app names!
    assert extract_lifecycle_target_apps("close Feishu, it's freezing") == ("Feishu",)
    assert evaluate_focus_gate(
        "cmd+q",
        goal_text="close Feishu, it's freezing",
        state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
        platform="macos",
        mode="drive",
    ).allowed is False
    assert extract_lifecycle_target_apps("close Chrome, let's check Mail") == ("Chrome",)
    assert evaluate_focus_gate(
        "cmd+q",
        goal_text="close Chrome, let's check Mail",
        state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
        platform="macos",
        mode="drive",
    ).allowed is False
    for polite_or_remark in (
        "close this tab, thanks",
        "close this window, thanks",
        "quit current app, thanks",
        "close this window, I am done",
        "close this tab, alright",
    ):
        assert extract_lifecycle_target_apps(polite_or_remark) == (), (
            f"Captured trailing remark as app: {polite_or_remark!r}"
        )
    assert extract_lifecycle_target_apps("close Slack, we are done") == ("Slack",)
    assert extract_lifecycle_target_apps("close Chrome, ok") == ("Chrome",)
    # Comma-separated real app lists still work!
    assert extract_lifecycle_target_apps("close Chrome, Slack") == ("Chrome", "Slack")
    assert extract_lifecycle_target_apps("close Chrome, Slack, and Notes") == ("Chrome", "Slack", "Notes")
    # R3 P2-1: Oxford-comma self-quit & generic-tab parity + adverb-prefixed action clauses rejected!
    dec_oxford_self = evaluate_focus_gate(
        "cmd+q",
        goal_text="close Chrome, Slack, and SeedDive",
        state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
        platform="macos",
        mode="drive",
        completed_apps=[("Google Chrome", "com.google.Chrome"), ("Slack", "com.tinyspeck.slackmacgap")],
    )
    assert dec_oxford_self.allowed is False and dec_oxford_self.self_quit_redirect is True
    assert evaluate_focus_gate(
        "cmd+w",
        goal_text="close Chrome, and this tab",
        state={"frontmost_app": "Safari", "frontmost_bundle": "com.apple.Safari"},
        platform="macos",
        mode="drive",
    ).allowed is True
    assert extract_lifecycle_target_apps("close Chrome, and finally open Notes") == ("Chrome",)
    assert extract_lifecycle_target_apps("close Chrome, actually open Notes") == ("Chrome",)
    assert extract_lifecycle_target_apps("close Chrome, maybe open Notes") == ("Chrome",)
    # R4 P1-1: Verb/negated comma clauses must NOT pollute generic_kinds or self-quit!
    for strict_en_comma in (
        "close Chrome, and open this file",
        "close Chrome, open this window",
        "close Chrome, edit this document",
        "close Chrome, check this page",
        "close Chrome, open the settings dialog",
        "close Chrome, not this window",
        "close Chrome, never close this tab",
        "close Chrome, do not close this tab",
        "close Chrome, not SeedDive",
    ):
        dec_strict = evaluate_focus_gate(
            "cmd+w",
            goal_text=strict_en_comma,
            state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
            platform="macos",
            mode="drive",
        )
        assert dec_strict.allowed is False and dec_strict.self_quit_redirect is False, (
            f"Comma clause disarmed focus gate: {strict_en_comma!r} -> {dec_strict}"
        )

    # R2 P2-1: Compound Chinese lifecycle verbs split cleanly into both apps (never "最小化计算器"!)
    assert extract_lifecycle_target_apps("关闭微信和最小化计算器") == ("微信", "计算器")
    assert extract_lifecycle_target_apps("关闭微信、最小化计算器") == ("微信", "计算器")
    assert extract_lifecycle_target_apps("关闭微信和隐藏计算器") == ("微信", "计算器")
    assert extract_lifecycle_target_apps("关闭微信、隐藏计算器") == ("微信", "计算器")
    assert extract_lifecycle_target_apps("关闭微信和退掉飞书") == ("微信", "飞书")
    assert extract_lifecycle_target_apps("关闭微信、关了飞书") == ("微信", "飞书")
    assert extract_lifecycle_target_apps("关闭微信、关一下飞书") == ("微信", "飞书")

    # R2 P2-2: Explicit login/settings windows & dialogs allow Cmd+W in mixed goals (while blocking Cmd+Q)
    for mixed_dialog_goal in (
        "先关闭飞书，再关掉登录窗口",
        "先关闭飞书，再关掉设置弹窗",
        "close Feishu and close the settings dialog",
        "close Feishu and close the login popup",
    ):
        assert evaluate_focus_gate(
            "cmd+w",
            goal_text=mixed_dialog_goal,
            state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
            platform="macos",
            mode="drive",
        ).allowed is True, f"Mixed dialog goal deadlocked on Cmd+W: {mixed_dialog_goal!r}"
        assert evaluate_focus_gate(
            "cmd+q",
            goal_text=mixed_dialog_goal,
            state={"frontmost_app": "Calculator", "frontmost_bundle": "com.apple.calculator"},
            platform="macos",
            mode="drive",
        ).allowed is False, f"Mixed dialog goal should still block Cmd+Q: {mixed_dialog_goal!r}"

    # R2 P1-2: Closing a tab (cmd+w) inside an opened app while it stays frontmost MUST keep
    # self._opened latched so subsequent focus drift to Terminal still triggers target_not_frontmost!
    async def _run() -> None:
        from freefall.stardive.dsl import ActionCommand
        from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg

        brain_host.as_brain_host(monkeypatch, "macos")
        holder: list[Session | None] = [None]
        sent_cmds: list[tuple[str, str]] = []

        class _ChromeTabWS(_FakeWS):
            async def send(self, raw) -> None:
                import json

                msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
                self.messages.append(msg)
                s = self._session_holder[0]
                if s is None or msg.get("type") != "computer.commands":
                    return
                for item in (msg.get("data") or {}).get("cmds") or []:
                    line = str(item.get("line") or "")
                    fg = str((s.state or {}).get("frontmost_app") or "")
                    sent_cmds.append((line, fg))
                    if line == 'open "Chrome"':
                        s.state = {"frontmost_app": "Google Chrome", "frontmost_bundle": "com.google.Chrome"}
                        s.resolve(
                            item["cmd_id"],
                            {
                                "ok": True,
                                "observed": {
                                    "via": "workspace",
                                    "open": "app",
                                    "opened_app": "Google Chrome",
                                    "opened_bundle": "com.google.Chrome",
                                },
                            },
                        )
                    else:
                        # cmd+w closes a tab -> Chrome stays frontmost!
                        s.resolve(item["cmd_id"], {"ok": True, "observed": {"via": "hid-events", "posted": "1"}})
                    seq = s.ring.seq + 1
                    image = _jpeg(color=(seq * 25 % 255, 80, 120))
                    asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + image)

        ws = _ChromeTabWS(holder)
        cfg = Config(stt="none", provider="fake:scripted", decider="local")
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.platform = "macos"
        session.owner = True
        session.owner_proof = True
        session.capabilities.update({"input.open_app", "ax.controls"})
        session.state = {"frontmost_app": "Finder", "frontmost_bundle": "com.apple.finder"}

        adapter = _StubAdapter([])
        agent = QwenDirectLiveAgent(session, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=6)
        session.live = agent
        await agent.start()
        session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))

        from freefall.stardive.dsl import DSLStreamParser

        def _parse_cmd(raw_line: str) -> ActionCommand:
            p = DSLStreamParser()
            evs = list(p.feed(raw_line + "\n")) + list(p.finish())
            return next(ev.command for ev in evs if ev.command is not None)

        f0 = session.ring.newest()
        rcpt1, ctrl1 = await agent._dispatch_dsl(
            _parse_cmd("open Chrome"),
            f0,
            0.1,
            goal_text="打开 Chrome，关掉当前标签页，然后输入 hello",
        )
        assert ctrl1 == "observe" and agent._opened == ("Google Chrome", "com.google.Chrome"), (rcpt1, ctrl1)

        f1 = session.ring.newest()
        rcpt2, ctrl2 = await agent._dispatch_dsl(
            ActionCommand("key", {"combo": "cmd+w"}, raw="key cmd+w"),
            f1,
            0.2,
            goal_text="打开 Chrome，关掉当前标签页，然后输入 hello",
        )
        assert ctrl2 == "observe"
        # Chrome stayed frontmost -> self._opened MUST remain latched!
        assert agent._opened == ("Google Chrome", "com.google.Chrome")

        # Now focus drifts unexpectedly to Terminal -> typing MUST be blocked with target_not_frontmost!
        session.state = {"frontmost_app": "Terminal", "frontmost_bundle": "com.apple.Terminal"}
        f2 = session.ring.newest()
        rcpt3, ctrl3 = await agent._dispatch_dsl(
            ActionCommand("type", {"text": "hello"}, raw="type hello"),
            f2,
            0.3,
            goal_text="打开 Chrome，关掉当前标签页，然后输入 hello",
        )
        assert (rcpt3, ctrl3) == ("target_not_frontmost", "observe")
        assert all(fg != "Terminal" for _, fg in sent_cmds), f"Leaked type to Terminal: {sent_cmds}"
        await agent.close()

    asyncio.run(_run())
