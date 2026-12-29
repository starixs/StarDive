"""Wave 8A & 8B parity tests: 100% macOS frontend UI, Agent Island, CornerAnswer, Tray, Onboarding, Quick Guide & i18n."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UI_DIR = ROOT / "clients" / "windows-app" / "ui"
TAURI_SRC = ROOT / "clients" / "windows-app" / "src-tauri" / "src"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


# --- Wave 8A: Agent Island, CornerAnswer & System Tray ---


def test_island_hides_on_idle_without_persistent_compact_handle():
    island_html = _read(UI_DIR / "island.html")
    island_js = _read(UI_DIR / "island.js")
    style_css = _read(UI_DIR / "style.css")

    assert 'id="islandHandle"' not in island_html
    assert 'id="confirmBar"' not in island_html
    assert "data-compact" not in island_js
    assert "data-compact" not in style_css
    assert "hide-island" in island_js
    assert "island-wake" in island_js
    # Caption is a non-button drag region, not a click-to-type button.
    assert '<button id="caption"' not in island_html
    assert 'id="caption"' in island_html
    assert "data-tauri-drag-region" in island_html


def test_island_motion_ports_macos_rose_clock_particles_and_voiceprint_freeze():
    island_js = _read(UI_DIR / "island.js")

    # 36 golden-angle particles, time-reversed pause morph, and error shake from RosePath.swift / IslandMark.swift.
    assert "2.399963" in island_js
    assert "particleCount" in island_js
    assert "seedOpacity" in island_js
    assert "shake" in island_js
    # Voiceprint freezes at its last live bar heights on pause instead of resetting immediately.
    assert "lastHeights" in island_js
    assert "frozenHeights" in island_js


def test_island_more_menu_matches_macos_agent_island():
    island_js = _read(UI_DIR / "island.js")

    assert "使用指南…" in island_js
    assert "复制诊断报告" in island_js
    assert "查看更新" in island_js
    assert "恢复默认位置" in island_js
    # Mac removed "关闭最近一条标注" from the island menu.
    assert "关闭最近一条标注" not in island_js


def test_corner_answer_supports_problem_routing_bottom_fade_and_outline():
    answer_js = _read(UI_DIR / "answer.js")
    answer_css = _read(UI_DIR / "answer.css")
    answer_rs = _read(TAURI_SRC / "answer.rs")

    assert "problemKind" in answer_js
    assert "登录锐识账号" in answer_js
    assert "选择屏幕…" in answer_js
    assert "选择应用…" not in answer_js
    assert "重新连接" in answer_js
    assert "重试上次指令" in answer_js
    assert "outline" in answer_js
    assert "linear-gradient" in answer_css
    for act in ("login", "reconnect", "retry", "account-settings", "privacy-settings"):
        assert f'"{act}"' in answer_rs


def test_tray_matches_macos_left_click_toggle_and_dynamic_bilingual_menu():
    main_rs = _read(TAURI_SRC / "main.rs")

    assert "show_menu_on_left_click(false)" in main_rs
    assert "on_tray_icon_event" in main_rs
    assert "sync_tray_state" in main_rs
    assert "hide-island" in main_rs
    assert "wake-island" in main_rs
    assert "reset-island-position" in main_rs
    assert "guide" in main_rs
    assert "使用指南…" in main_rs
    assert "Quick Guide…" in main_rs
    assert "唤起 Agent Island" in main_rs
    assert "Show Agent Island" in main_rs


# --- Wave 8B: 3-Step Onboarding, Quick Guide, Settings UX & Bilingual Parity ---


def test_onboarding_is_three_steps_with_quick_guide_and_no_forced_voice_step():
    index_html = _read(UI_DIR / "index.html")
    guide_js = UI_DIR / "guide.js"

    assert guide_js.is_file(), "clients/windows-app/ui/guide.js must exist to mirror FreefallCore/QuickGuide.swift"
    assert 'id="obGuideStep"' in index_html
    assert 'id="obGuide"' in index_html
    assert 'id="quickGuideModal"' in index_html
    assert 'id="obVoiceStep"' not in index_html
    assert "使用指南" in index_html


def test_quick_guide_module_generates_bilingual_macos_parity_content():
    guide_js = UI_DIR / "guide.js"
    assert guide_js.is_file()
    node_bin = shutil.which("node") or next(
        (p for p in ("/opt/homebrew/bin/node", "/usr/local/bin/node") if Path(p).is_file()),
        None,
    )
    if not node_bin:
        pytest.skip("node not available in this environment")
    script = f"""
const fs = require("node:fs");
const vm = require("node:vm");
const ctx = {{ globalThis: {{}} }};
ctx.globalThis = ctx;
vm.runInNewContext(fs.readFileSync({json.dumps(str(UI_DIR / "i18n.js"))}, "utf8"), ctx);
vm.runInNewContext(fs.readFileSync({json.dumps(str(guide_js))}, "utf8"), ctx);
const zh = ctx.StarDiveGuide.build({{
  usesPushToTalk: false,
  voiceToggle: "LeftShift+Z",
  taskToggle: "LeftShift+X",
  open: "Ctrl+Shift+Space",
  idlePauseMinutes: 5,
  confirmRisky: true,
  lang: "zh-Hans",
}});
const en = ctx.StarDiveGuide.build({{
  usesPushToTalk: false,
  voiceToggle: "LeftShift+Z",
  taskToggle: "LeftShift+X",
  open: "Ctrl+Shift+Space",
  idlePauseMinutes: 5,
  confirmRisky: true,
  lang: "en",
}});
console.log(JSON.stringify({{ zh, en }}));
"""
    proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
    data = json.loads(proc.stdout)

    zh = data["zh"]
    assert len(zh["habits"]) == 2
    assert "静音" in zh["habits"][0]["title"]
    assert "鼠标" in zh["habits"][1]["title"]
    assert "5 分钟" in zh["habits"][0]["detail"]
    assert [r["id"] for r in zh["shortcuts"]] == ["voice-toggle", "task-toggle", "end-turn"]
    assert zh["shortcuts"][0]["keycaps"] == ["左 Shift + Z"]
    assert len(zh["tips"]) == 2
    assert "6 秒自动收起" in zh["tips"][0]["text"]

    en = data["en"]
    assert len(en["habits"]) == 2
    assert "Mute" in en["habits"][0]["title"]
    assert "mouse" in en["habits"][1]["title"].lower()
    assert "5 min" in en["habits"][0]["detail"]
    assert not re.search(r"[\u4e00-\u9fff]", json.dumps(en, ensure_ascii=False))


def test_settings_matches_macos_safety_copy_annotations_and_guide_entries():
    index_html = _read(UI_DIR / "index.html")
    app_js = _read(UI_DIR / "app.js")

    # Old inaccurate safety copy removed; macOS #441 copy present.
    assert "退出应用、关闭窗口或标签页的快捷键仍会询问" not in index_html
    assert "付款、购买等消费操作和删除前询问" in index_html
    assert "请直接说出你的决定" in index_html
    # Tolerance uses segmented control + hidden select sync.
    assert 'id="toleranceSegments"' in index_html
    # Screen annotations toggle + Startup check update + Quick Guide links.
    assert 'id="drawingOn"' in index_html
    assert 'id="openGuideFromAbout"' in index_html
    assert 'id="openGuideFromShortcuts"' in index_html
    assert 'id="brandCheckUpdate"' in index_html
    assert 'id="startupCheckUpdate"' in index_html
    # Official general overview shows Raixis account instead of "当前模型".
    assert "锐识账号" in app_js


def test_i18n_catalog_covers_settings_onboarding_island_and_answer():
    i18n_js = _read(UI_DIR / "i18n.js")
    # Substantially expanded bilingual catalog covering all UI panes.
    entries = re.findall(r'^\s*"[^"]+"\s*:\s*"[^"]+"', i18n_js, flags=re.M)
    assert len(entries) >= 180
    for key in (
        "使用指南",
        "使用指南…",
        "恢复默认位置",
        "允许屏幕标注",
        "锐识账号",
        "登录锐识账号",
        "选择屏幕…",
        "重新连接",
        "重试上次指令",
        "我知道了",
    ):
        assert f'"{key}"' in i18n_js


# --- Wave 9: Line-by-Line Parity Deep Audit (CornerAnswer, Island Copy, Dialogue Consent, Settings, Tray & i18n) ---


def test_native_show_no_activate_wakes_webview2_controller_and_topmost():
    island_rs = _read(TAURI_SRC / "island.rs")
    answer_rs = _read(TAURI_SRC / "answer.rs")
    answer_js = _read(UI_DIR / "answer.js")

    # WebView2 controller visibility must be toggled explicitly alongside SW_SHOWNOACTIVATE,
    # otherwise a window created with visible=false or hidden via hide() stays blank on Windows 11.
    assert "SetIsVisible(true)" in island_rs
    assert "HWND_TOPMOST" in island_rs
    # answer_publish must position before show (avoiding (0,0) flash) and wake island via monitor-aware helper.
    assert "wake_island_no_activate" in answer_rs
    assert "as_f64" in answer_rs
    # answer.js must emit integer height even under 125%/150%/175% Windows DPI scaling.
    assert "Math.round(" in answer_js


def test_no_legacy_island_test_wording_or_brand_heading_leak():
    app_js = _read(UI_DIR / "app.js")
    island_js = _read(UI_DIR / "island.js")
    index_html = _read(UI_DIR / "index.html")

    # Never overwrite the island "正在聆听" slot with "星图锐识" or legacy/test live status copy.
    island_fn = app_js.split("function island(){", 1)[1]
    assert "星图锐识" not in island_fn, "Brand name '星图锐识' must never appear inside island() captions"
    forbidden_island_copy = [
        "正在聆听 · 自动断句",
        "已识别 · 可继续说",
        "已识别 · 判断意图",
        "执行中 · 可插话",
        "等待中 · 可插话",
        "任务已提交",
        "任务已完成",
        "正在听下一句",
        "本句已结束",
        "正在复查",
        "未提交操作",
        "核对语音",
        "直接说或点选 · ",
        "停顿后自动识别",
        "优先复用本机 Blurt 模型",
        "用于界面与安全链验证",
    ]
    for phrase in forbidden_island_copy:
        assert phrase not in app_js, f"Legacy wording still present in app.js: {phrase}"
        assert phrase not in island_js, f"Legacy wording still present in island.js: {phrase}"
        assert phrase not in index_html, f"Legacy wording still present in index.html: {phrase}"


def test_legacy_allow_cancel_options_stripped_for_dialogue_consent():
    app_js = _read(UI_DIR / "app.js")
    session_host_rs = _read(TAURI_SRC / "session_host.rs")

    assert "stripLegacyConfirmation" in app_js
    assert "允许本次" in app_js
    assert "可直接说「允许」或点击下方按钮确认。" in app_js
    assert "strip_legacy_confirmation" in session_host_rs
    assert "可直接说「允许」或点击下方按钮确认。" in session_host_rs
    # Live replies must not be arbitrarily truncated at 400 chars.
    assert ".chars().take(400)" not in session_host_rs


def test_corner_answer_not_wiped_by_status_progress_or_permanently_disabled():
    app_js = _read(UI_DIR / "app.js")

    # Status events must not clear CornerAnswer, and cornerEnabled must not permanently latch off on one error.
    assert "cornerReady" in app_js
    assert 'm.event==="status"' in app_js
    assert "if(corner!==next||!next)return;\n      cornerEnabled=false;" not in app_js


def test_island_surface_animation_stop_task_only_and_starter_window_height():
    island_js = _read(UI_DIR / "island.js")
    island_html = _read(UI_DIR / "island.html")
    main_rs = _read(TAURI_SRC / "main.rs")

    # Starters pill (104px + 10px pad + shadow) needs window height >= 124px to avoid bottom clipping.
    assert "starters.hidden?82:110" not in island_js
    # Island surface and pill animate together inside a shared wrapper.
    assert "islandStage" in island_html
    # Stop task button during live uses stop-task-only instead of killing the live mic.
    assert "stop-task-only" in main_rs
    assert "stop-task-only" in island_js or "stop-task-only" in _read(UI_DIR / "app.js")
    # Global Ctrl+Shift+Space only registered in OSS builds (retired in Official unified mode).
    assert "!official_build()" in main_rs


def test_settings_i18n_no_duplicate_keys_history_privacy_and_tray_defaults():
    i18n_js = _read(UI_DIR / "i18n.js")
    app_js = _read(UI_DIR / "app.js")
    main_rs = _read(TAURI_SRC / "main.rs")
    pinned_html = _read(UI_DIR / "pinned.html")

    # Zero duplicate keys in ZH_TO_EN.
    keys = re.findall(r'^\s*"([^"]+)"\s*:', i18n_js, flags=re.M)
    dupes = sorted({k for k in keys if keys.count(k) > 1})
    assert not dupes, f"Duplicate keys in i18n.js: {dupes}"
    # English "Listening paused" & "Just speak your request" match macOS CompanionNotice.swift.
    assert '"Listening paused"' in i18n_js
    assert '"Just speak your request"' in i18n_js
    # pinned.html loads i18n.js.
    assert 'src="i18n.js"' in pinned_html
    # History feedback button must NOT copy raw user task title/result into feedback fields (privacy parity).
    assert '"任务问题："+String(sel.title' not in app_js
    assert '结果："+(sel.result' not in app_js
    # Tray default must not show "取消静音" on fresh unstarted startup.
    assert "paused_unified: false" in main_rs
    # No blocking window.confirm() dialog on mic clear.
    assert "window.confirm(" not in app_js


def test_windows_task_token_limit_and_retired_step_failure_ui_parity():
    index_html = _read(UI_DIR / "index.html")
    app_js = _read(UI_DIR / "app.js")
    island_js = _read(UI_DIR / "island.js")
    i18n_js = _read(UI_DIR / "i18n.js")
    session_host_rs = _read(TAURI_SRC / "session_host.rs")

    # 1) Task token limit selector in Windows settings (Unlimited default + 1M/2M/5M)
    #    gated to StarDive fast-brain/official mode and wired to FREEFALL_LIVE_MAX_TOKENS.
    assert 'id="taskTokenLimitSection"' in index_html
    assert 'id="taskTokenLimit"' in index_html
    for opt in ('value="0"', 'value="1000000"', 'value="2000000"', 'value="5000000"'):
        assert opt in index_html
    assert "DEFAULT_TASK_TOKEN_LIMIT=0" in app_js
    assert "TASK_TOKEN_LIMIT_OPTIONS=[0,1000000,2000000,5000000]" in app_js
    assert "showsTaskTokenLimitSetting" in app_js
    assert "TASK_TOKEN_LIMIT_BUSY_KEY" in app_js
    assert "pendingTaskTokenLimitRestart" in app_js
    assert "populate_task_token_limit_env" in session_host_rs
    assert '"FREEFALL_LIVE_MAX_TOKENS"' in session_host_rs
    assert '"单次任务上限": "Task Token Limit"' in i18n_js
    assert '"无限制（默认）": "Unlimited (default)"' in i18n_js

    # 2) In-flight non-stopping single-step failure feedback retired on Windows island (#819 parity).
    assert "这一步没成功" not in island_js
    assert "That step didn't work" not in island_js
    assert 'stage==="failed_step"?"error"' not in island_js
    assert "m.ok===false||/^失败\\s*·|^Failed\\s*·/i.test" in app_js

    # 3) Execute real Node.js behavioral assertions against i18n.js, app.js helpers, and island.js.
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

// Verify JS syntax for app.js, island.js, i18n.js
for (const file of ["app.js", "island.js", "i18n.js"]) {{
  const src = fs.readFileSync({json.dumps(str(UI_DIR))} + "/" + file, "utf8");
  new vm.Script(src, {{ filename: file }});
}}

// Verify i18n translations for all task token limit strings
const i18nCtx = {{ globalThis: {{}} }};
i18nCtx.globalThis = i18nCtx;
vm.runInNewContext(fs.readFileSync({json.dumps(str(UI_DIR / "i18n.js"))}, "utf8"), i18nCtx);
const i18n = i18nCtx.StarDiveI18n;
assert.equal(i18n.translateText("单次任务上限", "en"), "Task Token Limit");
assert.equal(i18n.translateText("无限制（默认）", "en"), "Unlimited (default)");
assert.equal(i18n.translateText("100 万 Token", "en"), "1M tokens");
assert.equal(i18n.translateText("200 万 Token", "en"), "2M tokens");
assert.equal(i18n.translateText("500 万 Token", "en"), "5M tokens");

// Verify island.js status(..., "failed_step") never flashes error signal or failure copy while task runs
const els = {{}};
const noopCtx2d = new Proxy({{}}, {{ get: () => () => {{}} }});
const mkEl = (id) => {{
  const el = {{
    id, hidden: false, disabled: false, textContent: "", title: "", value: "",
    innerHTML: "", dataset: {{}}, children: [], style: {{ setProperty(){{}}, removeProperty(){{}} }},
    classList: {{ toggle(){{}}, add(){{}}, remove(){{}}, contains(){{ return false; }} }},
    setAttribute(){{}}, removeAttribute(){{}}, addEventListener(){{}}, append(){{}}, remove(){{}},
    matches(){{ return false; }},
    querySelector(){{ return mkEl(id + "-child"); }},
    querySelectorAll(){{ return []; }},
    getBoundingClientRect(){{ return {{ width: 40, height: 24 }}; }},
    getContext(){{ return noopCtx2d; }},
    contains(){{ return false; }},
  }};
  return el;
}};
for (const id of [
  "pill","caption","editor","prompt","sendCommand","keyboard","mic","more","stop",
  "starters","foldIsland","voiceSignal","wave","islandMenu","islandStage"
]) els[id] = mkEl(id);
els.voiceSignal.parentElement = els.pill;
els.voiceSignal.firstElementChild = mkEl("voiceCanvas");
const head = mkEl("head"), sub = mkEl("sub");
els.caption.querySelector = (sel) => sel === "strong" ? head : sub;
els.caption.lastElementChild = sub;
els.wave.querySelectorAll = () => [];

let lastSignal = null;
const islandCtx = {{
  window: {{}},
  $: (id) => els[id] || (els[id] = mkEl(id)),
  panel: () => Promise.resolve(),
  invoke: () => Promise.resolve(),
  listen: () => Promise.resolve(() => {{}}),
  continuous: (p) => p.speech === "raixis-live",
  prefKey: () => "prefs",
  svg: (d) => "<svg>" + d + "</svg>",
  voiceShortcutDisplay: (s) => s || "",
  SHORTCUT_KEY_NAMES: {{}},
  official: true,
  addEventListener(){{}},
  Path2D: class Path2D {{}},
  performance: {{ now: () => 0 }},
  devicePixelRatio: 1,
  document: {{
    getElementById: (id) => els[id] || (els[id] = mkEl(id)),
    createElement: (tag) => mkEl(tag),
    body: mkEl("body"),
    addEventListener(){{}},
  }},
  localStorage: {{ getItem(){{ return null; }}, setItem(){{}} }},
  matchMedia: () => ({{ matches: true, addEventListener(){{}} }}),
  requestAnimationFrame: () => 0,
  cancelAnimationFrame: () => {{}},
  setTimeout: () => 1,
  clearTimeout: () => {{}},
  StarDiveI18n: i18n,
  __TAURI__: {{ core: {{ invoke: () => Promise.resolve() }}, event: {{ listen: () => Promise.resolve(() => {{}}) }} }},
}};
islandCtx.window = islandCtx;
islandCtx.globalThis = islandCtx;
vm.runInNewContext(fs.readFileSync({json.dumps(str(UI_DIR / "island.js"))}, "utf8"), islandCtx);

// Spy on motion.update by capturing voiceSignal dataset/aria or rendering through real islandMotion
const origIslandMotion = islandCtx.islandMotion;
islandCtx.islandMotion = (mark, wave) => {{
  const m = origIslandMotion(mark, wave);
  return {{
    ...m,
    update(sig, act) {{
      lastSignal = sig;
      return m.update(sig, act);
    }},
  }};
}};

const view = islandCtx.createIslandView({{
  snapshot: () => ({{
    p: {{ mode: "drive", speech: "raixis-live", uiLanguage: "zh-Hans", voiceShortcut: "LeftShift+Z", taskShortcut: "LeftShift+X" }},
    live: {{ connected: true, muted: false, working: true, planning: false }},
    editing: false, busy: true, cancelling: false, recording: null, approval: "", card: null,
    pausedByIdleSilence: false, listeningPaused: false, liveConfirmationNote: false,
  }}),
  edit(){{}}, send(){{}}, submit(){{}}, pause(){{}}, stopTask(){{}}, changeMode(){{}}, close(){{}},
}});
view.status("正在执行", "点击", "step");
assert.equal(head.textContent, "正在执行");
assert.equal(sub.textContent, "点击");
assert.equal(lastSignal, "working");

// Legacy/in-flight failed_step while task is still running must smoothly revert to thinking, never error.
view.status("这一步没成功", "失败 · 输入文字", "failed_step");
assert.notEqual(lastSignal, "error");
assert.equal(lastSignal, "thinking");
assert.equal(head.textContent, "正在理解");
assert.equal(sub.textContent, "");

// Terminal problem card MUST still display error signal on the island.
const problemView = islandCtx.createIslandView({{
  snapshot: () => ({{
    p: {{ mode: "drive", speech: "raixis-live", uiLanguage: "zh-Hans" }},
    live: {{ connected: true, muted: false, working: false, planning: false }},
    editing: false, busy: false, cancelling: false, recording: null, approval: "",
    card: {{ kind: "problem", text: "无法核实当前输入焦点，为防误输入已停止。" }},
    pausedByIdleSilence: false, listeningPaused: false, liveConfirmationNote: false,
  }}),
  edit(){{}}, send(){{}}, submit(){{}}, pause(){{}}, stopTask(){{}}, changeMode(){{}}, close(){{}},
}});
problemView.render();
assert.equal(lastSignal, "error");
"""
    res = subprocess.run([node, "-e", script], capture_output=True, text=True, encoding="utf-8", check=False)
    assert res.returncode == 0, f"Node parity assertions failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
