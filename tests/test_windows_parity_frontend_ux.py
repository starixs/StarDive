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


def test_windows_task_token_limit_lifecycle_live_defer_config_preservation_and_busy_recovery(tmp_path: Path):
    """#884 parity: defer during active Live without panel('stop'), preserve config.toml on default, never stick busy."""
    app_js = _read(UI_DIR / "app.js")
    session_host_rs = _read(TAURI_SRC / "session_host.rs")

    # 1) Never kill active Live listening via panel("stop") when taskTokenLimit changes or flushes.
    sync_fn = app_js.split("function syncTaskTokenLimitBusy(){", 1)[1].split("function publishActivity(){", 1)[0]
    assert 'panel("stop")' not in sync_fn, "syncTaskTokenLimitBusy must never kill Live via panel('stop')"
    busy_fn = app_js.split("function isTaskTokenLimitBusy(){", 1)[1].split("function syncTaskTokenLimitBusy(){", 1)[0]
    assert "live&&!live.closing" in busy_fn, "isTaskTokenLimitBusy must cover any open continuous Live session"
    assert "onlyTokenLimitChanged" in app_js
    assert "taskTokenLimitExplicit" in app_js
    assert "reconcileTaskTokenLimitBusy" in app_js

    # 2) Rust session_host must NOT unconditionally export FREEFALL_LIVE_MAX_TOKENS=0 overriding user config.toml.
    fn_block = session_host_rs.split("fn populate_task_token_limit_env", 1)[1].split("fn populate_turn_mic_env", 1)[0]
    assert "taskTokenLimitExplicit" in fn_block
    assert "limit > 0 || explicit" in fn_block
    norm_block = session_host_rs.split("fn normalized_task_token_limit", 1)[1].split(
        "fn populate_task_token_limit_env", 1
    )[0]
    assert ".unwrap_or(0)" not in norm_block, "invalid taskTokenLimit must return None instead of coercing to 0"

    # 3) Real JS execution check (uses Node when installed, or macOS JavaScriptCore as local fallback).
    node = shutil.which("node")
    jsc = "/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc"
    if node is None and not Path(jsc).is_file():
        pytest.skip("neither node nor jsc available")

    js_probe = f"""
const src = {json.dumps(app_js)};
const storageMap = new Map();
const listeners = new Map();
const tauriListeners = new Map();
const panelCalls = [];
const requestCalls = [];
const invokeResponses = {{}};
const els = {{}};
const mkEl = (id) => ({{
  id, hidden: false, disabled: false, value: "", textContent: "", innerHTML: "", title: "",
  dataset: {{}}, style: {{ setProperty(){{}} }},
  classList: {{ toggle(){{}}, add(){{}}, remove(){{}}, contains(){{ return false; }} }},
  setAttribute(){{}}, addEventListener(){{}}, focus(){{}}, blur(){{}}, setCustomValidity(){{}}, reportValidity(){{}},
  closest(){{ return els.pill || (els.pill = mkEl("pill")); }},
  querySelector(){{ return els[id + "_child"] || (els[id + "_child"] = mkEl(id + "_child")); }},
  querySelectorAll(){{ return []; }},
  replaceChildren(){{}},
  getClientRects(){{ return []; }},
  firstElementChild: {{ textContent: "", append(){{}} }},
  lastElementChild: {{ textContent: "" }},
}});
for (const id of ["caption","prompt","editor","destination","keyboard","mic","more","stop","voiceSignal","surfaceSlot","pill"]) {{
  els[id] = mkEl(id);
}}
const assertEq = (a, b, msg) => {{
  if (JSON.stringify(a) !== JSON.stringify(b)) throw new Error((msg || "assertEq") + ": " + JSON.stringify(a) + " !== " + JSON.stringify(b));
}};
const localStorage = {{
  getItem: (k) => storageMap.has(k) ? storageMap.get(k) : null,
  setItem: (k, v) => storageMap.set(k, String(v)),
  removeItem: (k) => storageMap.delete(k),
}};
const addEventListener = (name, fn) => {{
  if (!listeners.has(name)) listeners.set(name, []);
  listeners.get(name).push(fn);
}};
const dispatch = (name, ev) => {{
  for (const fn of (listeners.get(name) || [])) fn(ev);
}};
let resolveLiveReq = null;
let rejectLiveReq = null;
const __TAURI__ = {{
  core: {{
    invoke: (name, args = {{}}) => {{
      if (name === "official_build") return Promise.resolve(true);
      if (name === "panel") {{ panelCalls.push(args.action); return Promise.resolve(); }}
      if (name === "request") {{
        requestCalls.push(args.req);
        if (args.req.op === "live") {{
          return new Promise((res, rej) => {{ resolveLiveReq = res; rejectLiveReq = rej; }});
        }}
        if (invokeResponses.requestFail) return Promise.reject(new Error("host disconnected"));
        return Promise.resolve({{ text: "ok", completed: true }});
      }}
      if (name === "native_mic_start") return Promise.resolve({{ ok: true, mode: "wasapi", deviceId: "mic-1" }});
      if (name === "native_mic_stop") return Promise.resolve();
      if (name === "native_mic_gate") return Promise.resolve();
      if (name === "answer_available") return Promise.resolve(true);
      if (name === "island_activity") return Promise.resolve(false);
      return Promise.resolve();
    }},
  }},
  event: {{
    listen: (name, fn) => {{
      tauriListeners.set(name, fn);
      return Promise.resolve(() => {{ tauriListeners.delete(name); }});
    }},
  }},
}};
const document = {{
  hidden: false,
  body: mkEl("body"),
  getElementById: (id) => (id === "settings" ? null : (els[id] || (els[id] = mkEl(id)))),
  querySelector: () => null,
  createElement: (tag) => mkEl(tag),
}};
const window = {{
  __TAURI__, localStorage, addEventListener, document,
  speechSynthesis: {{ getVoices: () => [], cancel(){{}} }},
  crypto: {{
    randomUUID: () => "uuid-1",
    subtle: {{ digest: () => Promise.resolve(new Uint8Array([1, 2, 3, 4]).buffer) }},
  }},
  TextEncoder: class {{ encode(s) {{ return new Uint8Array([...String(s)].map((c) => c.charCodeAt(0))); }} }},
  AudioContext: class {{ constructor(){{ this.state = "running"; }} resume(){{ return Promise.resolve(); }} close(){{ this.state = "closed"; }} }},
  performance: {{ now: () => 0 }},
  navigator: {{ mediaDevices: {{}} }},
  requestAnimationFrame: () => 0,
  setTimeout: () => 1,
  clearTimeout: () => {{}},
  setInterval: () => 1,
  clearInterval: () => {{}},
  createIslandView: (api) => {{
    islandApi = api;
    return {{ render(){{}}, status(){{}}, wake(){{}}, hideMenu(){{}}, volume(){{}}, markDone(){{}}, completed(){{}}, expand(){{}}, dismiss(){{}} }};
  }},
}};
for (const [k, v] of Object.entries(window)) {{
  Object.defineProperty(globalThis, k, {{ value: v, configurable: true, writable: true }});
}}
Object.defineProperty(globalThis, "window", {{ value: window, configurable: true, writable: true }});
const fn = new Function(src + "\\nreturn {{ prefs, sessionOptions, save }};");
const api = fn();
Promise.resolve().then(async () => {{
  await new Promise((r) => {{
    let n = 0;
    const drain = () => (++n < 8 ? Promise.resolve().then(drain) : r());
    drain();
  }});

  // A) Untouched default omits taskTokenLimit so config.toml is preserved.
  const defP = api.prefs(JSON.stringify({{ mode: "drive" }}));
  assertEq(defP.taskTokenLimit, 0, "default limit");
  assertEq(defP.taskTokenLimitExplicit, false, "default not explicit");
  const defOpts = api.sessionOptions(defP, "task");
  assertEq("taskTokenLimit" in defOpts, false, "default must omit taskTokenLimit");
  assertEq("taskTokenLimitExplicit" in defOpts, false, "default must omit taskTokenLimitExplicit");

  // Corrupted non-numeric saved values ("" / false) must never masquerade as explicit 0.
  for (const badVal of ["", false, "0", null]) {{
    const badP = api.prefs(JSON.stringify({{ taskTokenLimit: badVal, taskTokenLimitExplicit: true }}));
    assertEq(badP.taskTokenLimit, 0, "corrupt limit resets to 0");
    assertEq(badP.taskTokenLimitExplicit, false, "corrupt limit must not be explicit: " + JSON.stringify(badVal));
    const badOpts = api.sessionOptions(badP, "task");
    assertEq("taskTokenLimit" in badOpts, false, "corrupt limit must omit taskTokenLimit");
  }}

  // Finite preset exports numeric limit; explicit Unlimited (0) exports limit=0 + explicit=true.
  const cappedOpts = api.sessionOptions({{ ...defP, taskTokenLimit: 2000000, taskTokenLimitExplicit: true }}, "task");
  assertEq(cappedOpts.taskTokenLimit, 2000000, "finite limit exported");
  const explicitZeroOpts = api.sessionOptions({{ ...defP, taskTokenLimit: 0, taskTokenLimitExplicit: true }}, "task");
  assertEq(explicitZeroOpts.taskTokenLimit, 0, "explicit 0 exported");
  assertEq(explicitZeroOpts.taskTokenLimitExplicit, true, "explicit 0 flag exported");

  // B) Start continuous Live listening (connected & idle): busy key must be "1" and changing ONLY taskTokenLimit must NEVER call panel("stop").
  const liveInvoke = tauriListeners.get("island-invoke");
  assertEq(typeof liveInvoke, "function", "island-invoke registered");
  const liveRun = liveInvoke();
  await new Promise((r) => {{
    let n = 0;
    const drain = () => (++n < 16 ? Promise.resolve().then(drain) : r());
    drain();
  }});
  const liveRecv = tauriListeners.get("live");
  assertEq(typeof liveRecv, "function", "live listener registered");
  liveRecv({{ payload: {{ stream: "uuid-1", kind: "state", on: true }} }});
  assertEq(localStorage.getItem("task-token-limit-busy"), "1", "active idle live must set busy=1");

  const beforeStr = JSON.stringify({{ ...defP, taskTokenLimit: 0, taskTokenLimitExplicit: false }});
  const afterStr = JSON.stringify({{ ...defP, taskTokenLimit: 2000000, taskTokenLimitExplicit: true }});
  localStorage.setItem("prefs", afterStr);
  panelCalls.length = 0;
  dispatch("storage", {{ key: "prefs", oldValue: beforeStr, newValue: afterStr }});
  assertEq(panelCalls.includes("stop"), false, "changing taskTokenLimit during active Live must NEVER call panel('stop')");

  // Muted-but-open Live session must ALSO keep busy="1" and defer without panel("stop").
  liveRecv({{ payload: {{ stream: "uuid-1", kind: "audio_paused", paused: true, taskActive: false }} }});
  assertEq(localStorage.getItem("task-token-limit-busy"), "1", "muted open live must keep busy=1");
  // External overwrite of task-token-limit-busy to "0" (e.g. stale main reconcile/cancel race)
  // while Live is open must be immediately re-asserted to "1" by island().
  localStorage.setItem("task-token-limit-busy", "0");
  dispatch("storage", {{ key: "task-token-limit-busy", oldValue: "1", newValue: "0" }});
  assertEq(localStorage.getItem("task-token-limit-busy"), "1", "external 0 overwrite during active Live must be re-asserted to 1");
  const after5mStr = JSON.stringify({{ ...defP, taskTokenLimit: 5000000, taskTokenLimitExplicit: true }});
  localStorage.setItem("prefs", after5mStr);
  dispatch("storage", {{ key: "prefs", oldValue: afterStr, newValue: after5mStr }});
  assertEq(panelCalls.includes("stop"), false, "changing taskTokenLimit during muted Live must NEVER call panel('stop')");

  // C) Even if the Live IPC request rejects (host crash/disconnect), task-token-limit-busy must reset to "0" without calling panel("stop").
  rejectLiveReq(new Error("host crashed"));
  await liveRun;
  assertEq(localStorage.getItem("task-token-limit-busy"), "0", "busy must reset to 0 after live crash/rejection");
  assertEq(panelCalls.includes("stop"), false, "deferred flush after Live ends must NEVER call panel('stop')");

  // D) Active question card (idleUi answer with question=true) sets busy="1", and external overwrite
  // to "0" (e.g. main reconcileTaskTokenLimitBusy seeing island_activity=false) is immediately re-asserted to "1".
  const progressRecv = tauriListeners.get("progress");
  progressRecv({{ payload: {{ idleUi: true, event: "answer", text: "要继续吗？", question: true, final: true }} }});
  assertEq(localStorage.getItem("task-token-limit-busy"), "1", "active question card must set busy=1");
  localStorage.setItem("task-token-limit-busy", "0");
  dispatch("storage", {{ key: "task-token-limit-busy", oldValue: "1", newValue: "0" }});
  assertEq(localStorage.getItem("task-token-limit-busy"), "1", "external 0 overwrite during active question card must be re-asserted to 1");
  tauriListeners.get("answer_escape")({{ payload: null }});
  assertEq(localStorage.getItem("task-token-limit-busy"), "0", "dismissing question card clears busy to 0");

  // E) Pending confirmation sets busy="1", and cancel resets it cleanly to "0".
  const confirmReq = tauriListeners.get("confirm_request");
  confirmReq({{ payload: {{ confirmId: "cf-1", summary: "删除文件", remainingMs: 30000, expiresAtMs: Date.now() + 30000 }} }});
  assertEq(localStorage.getItem("task-token-limit-busy"), "1", "pending confirm must set busy=1");
  tauriListeners.get("cancel")({{ payload: null }});
  assertEq(localStorage.getItem("task-token-limit-busy"), "0", "cancel must clear busy back to 0");

  // F) pagehide with BOTH active Live and an active CornerAnswer card must leave task-token-limit-busy="0"
  // (never re-asserting "1" by running present(null) before live.close()).
  const liveRun2 = liveInvoke();
  await new Promise((r) => {{
    let n = 0;
    const drain = () => (++n < 16 ? Promise.resolve().then(drain) : r());
    drain();
  }});
  const liveRecv2 = tauriListeners.get("live");
  liveRecv2({{ payload: {{ stream: "uuid-1", kind: "state", on: true }} }});
  liveRecv2({{ payload: {{ stream: "uuid-1", kind: "transcript", role: "agent", text: "要继续吗？", question: true, final: true }} }});
  assertEq(localStorage.getItem("task-token-limit-busy"), "1", "live+corner active before pagehide");
  dispatch("pagehide", {{}});
  assertEq(localStorage.getItem("task-token-limit-busy"), "0", "pagehide with active live+corner must leave busy=0");
  resolveLiveReq({{ stopped: true }});
  await liveRun2;
  if (typeof print === "function") print("JS_OK");
}}).catch((err) => {{
  const detail = (err && (err.message || String(err))) + "\\n" + (err && err.stack || "");
  if (typeof print === "function") print("JS_FAIL: " + detail);
  else console.error("JS_FAIL:", detail);
  if (typeof process !== "undefined") process.exit(1);
  throw err;
}});
"""
    probe_file = tmp_path / "token_limit_lifecycle_probe.js"
    probe_file.write_text(js_probe, encoding="utf-8")
    if node is not None:
        res = subprocess.run([node, str(probe_file)], capture_output=True, text=True, encoding="utf-8", check=False)
        assert res.returncode == 0, f"Node lifecycle assertions failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
    else:
        res = subprocess.run([jsc, str(probe_file)], capture_output=True, text=True, encoding="utf-8", check=False)
        assert res.returncode == 0 and "JS_OK" in res.stdout and "JS_FAIL:" not in res.stdout, (
            f"JSC lifecycle assertions failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
        )


# --- Phase 2 Wave 2a (PR 2-F): CAP-UX-02 (#884), CAP-UX-04 (#419) & #871 README Parity ---


def _run_js_probe(tmp_path: Path, filename: str, script: str) -> None:
    node = shutil.which("node")
    jsc = "/System/Library/Frameworks/JavaScriptCore.framework/Versions/Current/Helpers/jsc"
    if node is None and not Path(jsc).is_file():
        pytest.skip("neither node nor jsc available")
    probe_file = tmp_path / filename
    probe_file.write_text(script, encoding="utf-8")
    if node is not None:
        res = subprocess.run([node, str(probe_file)], capture_output=True, text=True, encoding="utf-8", check=False)
        assert res.returncode == 0 and "JS_OK" in res.stdout and "JS_FAIL:" not in res.stdout, (
            f"Node probe {filename} failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
        )
    else:
        res = subprocess.run([jsc, str(probe_file)], capture_output=True, text=True, encoding="utf-8", check=False)
        assert res.returncode == 0 and "JS_OK" in res.stdout and "JS_FAIL:" not in res.stdout, (
            f"JSC probe {filename} failed:\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}"
        )


def test_windows_terminal_only_error_feedback_no_substring_guessing_and_failed_steps(tmp_path: Path):
    """CAP-UX-02.windows (#884): terminal-only Corner Answer errors, structured routing, failed steps in history."""
    session_host_rs = _read(TAURI_SRC / "session_host.rs")
    app_js = _read(UI_DIR / "app.js")

    # 1) Rust session_host retires substring-rewriting friendly_problem helpers and uses structured classification.
    assert "fn friendly_problem(" not in session_host_rs
    assert "fn friendly_problem_with_code(" not in session_host_rs
    assert "fn is_ollama_unreachable(" not in session_host_rs
    assert "fn format_brain_error(" in session_host_rs
    assert "fn classify_brain_error(" in session_host_rs
    assert "fn should_abort_task_immediately(" in session_host_rs
    assert "fn should_suppress_followup_live_error(" in session_host_rs
    assert "fn validate_for_run_code(" in session_host_rs
    assert "fn ensure_connected_session_coded<" in session_host_rs
    assert "fn take_live_state_terminal_error(" in session_host_rs
    assert "fn emit_task_terminal_error(" in session_host_rs
    assert "fn emit_live_terminal_error(" in session_host_rs
    assert "e.speech_fallback == Some(true)" not in session_host_rs
    assert '"done" | "stopped" | "failed"' in session_host_rs
    assert '"terminal":' in session_host_rs
    assert '"problemKind":' in session_host_rs
    assert '"settingsPane":' in session_host_rs

    # 2) Rust TaskTrace records failed executed steps into task-history.json and syncs before early loop exits.
    assert "fn record_command_result(" in session_host_rs
    assert "fn record_pump_commands_and_results" in session_host_rs
    assert "失败 · " in session_host_rs
    assert '"stepDetails"' in session_host_rs

    # 3) app.js retires classifyProblem(text) and text-regex settings routing completely.
    assert "function classifyProblem(" not in app_js
    assert "/权限|共享范围|录屏/.test(" not in app_js
    assert "function resolveProblemRouting(" in app_js
    assert '["active","done","stopped","failed"].includes(m.state)' in app_js

    # 4) Execute real JS behavioral assertions (JSC + Node 24 compatible) against app.js.
    js_probe = f"""
const src = {json.dumps(app_js)};
const storageMap = new Map();
const listeners = new Map();
const tauriListeners = new Map();
const panelCalls = [];
const publishedCards = [];
const els = {{}};
const mkEl = (id) => ({{
  id, hidden: false, disabled: false, value: "", textContent: "", innerHTML: "", title: "",
  dataset: {{}}, style: {{ setProperty(){{}} }},
  classList: {{ toggle(){{}}, add(){{}}, remove(){{}}, contains(){{ return false; }} }},
  setAttribute(){{}}, removeAttribute(){{}}, addEventListener(){{}}, focus(){{}}, blur(){{}},
  setCustomValidity(){{}}, reportValidity(){{}},
  closest(){{ return els.pill || (els.pill = mkEl("pill")); }},
  querySelector(){{ return els[id + "_child"] || (els[id + "_child"] = mkEl(id + "_child")); }},
  querySelectorAll(){{ return []; }},
  replaceChildren(){{}},
  getClientRects(){{ return []; }},
  firstElementChild: {{ textContent: "", append(){{}} }},
  lastElementChild: {{ textContent: "" }},
}});
for (const id of ["caption","prompt","editor","destination","keyboard","mic","more","stop","voiceSignal","surfaceSlot","pill"]) {{
  els[id] = mkEl(id);
}}
const assertEq = (a, b, msg) => {{
  if (JSON.stringify(a) !== JSON.stringify(b)) {{
    throw new Error((msg || "assertEq") + ": " + JSON.stringify(a) + " !== " + JSON.stringify(b));
  }}
}};
const localStorage = {{
  getItem: (k) => storageMap.has(k) ? storageMap.get(k) : null,
  setItem: (k, v) => storageMap.set(k, String(v)),
  removeItem: (k) => storageMap.delete(k),
}};
const addEventListener = (name, fn) => {{
  if (!listeners.has(name)) listeners.set(name, []);
  listeners.get(name).push(fn);
}};
let resolveLiveReq = null, rejectLiveReq = null, activeLiveStream = "";
let resolveTaskReq = null, rejectTaskReq = null, activeTaskJournalId = "";
let islandApi = null;
let cardSeq = 0;
const __TAURI__ = {{
  core: {{
    invoke: (name, args = {{}}) => {{
      if (name === "official_build") return Promise.resolve(true);
      if (name === "panel") {{ panelCalls.push(args.action); return Promise.resolve(); }}
      if (name === "answer_available") return Promise.resolve(true);
      if (name === "answer_publish") {{ publishedCards.push(args.card); return Promise.resolve(); }}
      if (name === "native_mic_start") return Promise.resolve({{ ok: true, mode: "wasapi", deviceId: "mic-1" }});
      if (name === "native_mic_stop" || name === "native_mic_gate" || name === "island_activity" || name === "island_focus") return Promise.resolve();
      if (name === "request" && args.req.op === "live") {{
        activeLiveStream = args.req.stream;
        return new Promise((res, rej) => {{ resolveLiveReq = res; rejectLiveReq = rej; }});
      }}
      if (name === "request" && args.req.op === "task") {{
        activeTaskJournalId = args.req.journalId;
        return new Promise((res, rej) => {{ resolveTaskReq = res; rejectTaskReq = rej; }});
      }}
      return Promise.resolve({{ text: "ok", completed: true }});
    }},
  }},
  event: {{
    listen: (name, fn) => {{
      tauriListeners.set(name, fn);
      return Promise.resolve(() => {{ tauriListeners.delete(name); }});
    }},
  }},
}};
const document = {{
  hidden: false,
  body: mkEl("body"),
  getElementById: (id) => (id === "settings" ? null : (els[id] || (els[id] = mkEl(id)))),
  querySelector: () => null,
  createElement: (tag) => mkEl(tag),
}};
const window = {{
  __TAURI__, localStorage, addEventListener, document,
  speechSynthesis: {{ getVoices: () => [], cancel(){{}} }},
  crypto: {{
    randomUUID: () => "card-" + (++cardSeq),
    subtle: {{ digest: () => Promise.resolve(new Uint8Array([1, 2, 3, 4]).buffer) }},
  }},
  TextEncoder: class {{ encode(s) {{ return new Uint8Array([...String(s)].map((c) => c.charCodeAt(0))); }} }},
  AudioContext: class {{ constructor(){{ this.state = "running"; }} resume(){{ return Promise.resolve(); }} close(){{ this.state = "closed"; }} }},
  performance: {{ now: () => 0 }},
  navigator: {{ mediaDevices: {{}} }},
  requestAnimationFrame: () => 0,
  setTimeout: () => 1,
  clearTimeout: () => {{}},
  setInterval: () => 1,
  clearInterval: () => {{}},
  createIslandView: (api) => {{
    islandApi = api;
    return {{ render(){{}}, status(){{}}, wake(){{}}, hideMenu(){{}}, volume(){{}}, markDone(){{}}, completed(){{}}, expand(){{}}, dismiss(){{}} }};
  }},
}};
for (const [k, v] of Object.entries(window)) {{
  Object.defineProperty(globalThis, k, {{ value: v, configurable: true, writable: true }});
}}
Object.defineProperty(globalThis, "window", {{ value: window, configurable: true, writable: true }});
const fn = new Function(src);
fn();

const drain = (n = 16) => new Promise((r) => {{
  let i = 0;
  const step = () => (++i < n ? Promise.resolve().then(step) : r());
  step();
}});

Promise.resolve().then(async () => {{
  await drain(12);

  // A) Non-terminal progress error (terminal: false) must stay silent on Corner Answer.
  const progressRecv = tauriListeners.get("progress");
  const count0 = publishedCards.length;
  progressRecv({{ payload: {{ idleUi: true, event: "error", terminal: false, code: "step_failed", text: "单步重试" }} }});
  assertEq(publishedCards.length, count0, "non-terminal progress error must not publish Corner Answer");

  // B) Terminal progress error drives problemKind & settingsPane strictly from structured metadata, NOT prose!
  progressRecv({{ payload: {{
    idleUi: true, event: "error", terminal: true, code: "capture_start",
    problemKind: "needs_target", settingsPane: "privacy-settings",
    text: "opaque failure with zero keywords",
  }} }});
  const card1 = publishedCards[publishedCards.length - 1];
  assertEq(card1.kind, "problem", "terminal progress error must publish problem card");
  assertEq(card1.problemKind, "needs_target", "structured problemKind preserved without substring match");
  panelCalls.length = 0;
  tauriListeners.get("answer_action")({{ payload: {{ id: card1.id, action: "settings" }} }});
  assertEq(panelCalls[panelCalls.length - 1], "privacy-settings", "settings button routes via structured settingsPane");

  // C) Prose containing old heuristic substrings ("未登录", "权限", "共享范围", "录屏") without matching
  // structured code must NOT be misclassified or hijacked into raixis_signin / privacy-settings!
  progressRecv({{ payload: {{
    idleUi: true, event: "error", terminal: true, code: "task",
    problemKind: "generic", settingsPane: "settings",
    text: "页面正文提到了未登录、权限、共享范围和录屏按钮，但这是普通任务错误。",
  }} }});
  const card2 = publishedCards[publishedCards.length - 1];
  assertEq(card2.kind, "problem", "generic terminal problem card published");
  assertEq(card2.problemKind, "generic", "must NOT substring-classify prose into raixis_signin or needs_target");
  panelCalls.length = 0;
  tauriListeners.get("answer_action")({{ payload: {{ id: card2.id, action: "settings" }} }});
  assertEq(panelCalls[panelCalls.length - 1], "settings", "must NOT regex-redirect settings to privacy-settings");

  // D) Active Live session: non-terminal turn_error stays silent, task state="failed" clears working/planning,
  //    and liveCall catch(e) NEVER clobbers an already-emitted structured turn_error (raixis_signin).
  const liveRun = tauriListeners.get("island-invoke")();
  await drain(16);
  const liveRecv = tauriListeners.get("live");
  const beforeLiveNonTerm = publishedCards.length;
  liveRecv({{ payload: {{ stream: activeLiveStream, kind: "state", on: true }} }});
  liveRecv({{ payload: {{ stream: activeLiveStream, kind: "task", state: "active", taskId: "t-1" }} }});
  assertEq(islandApi.snapshot().live.working, true, "task active sets live.working=true");
  liveRecv({{ payload: {{ stream: activeLiveStream, kind: "turn_error", terminal: false, code: "task", text: "中间重试错误" }} }});
  assertEq(publishedCards.length, beforeLiveNonTerm, "non-terminal live turn_error must stay silent");

  liveRecv({{ payload: {{
    stream: activeLiveStream, kind: "turn_error", terminal: true,
    code: "auth_expired", problemKind: "raixis_signin", settingsPane: "account-settings",
    text: "opaque auth error",
  }} }});
  liveRecv({{ payload: {{ stream: activeLiveStream, kind: "task", state: "failed", taskId: "t-1" }} }});
  assertEq(islandApi.snapshot().live.working, false, "task failed must clear live.working");
  assertEq(islandApi.snapshot().live.planning, false, "task failed must clear live.planning");
  assertEq(islandApi.snapshot().live.taskId, null, "task failed must clear live.taskId");
  const card3 = publishedCards[publishedCards.length - 1];
  assertEq(card3.kind, "problem", "terminal live turn_error publishes problem card");
  assertEq(card3.problemKind, "raixis_signin", "structured auth_expired maps to raixis_signin");
  assertEq(card3.text, "opaque auth error", "brain error copy passed through untouched");

  // Rejecting request("live") right after turn_error must NOT overwrite raixis_signin with live_error/reconnect!
  rejectLiveReq("gateway closed 4401");
  await liveRun;
  const cardAfterReject = publishedCards[publishedCards.length - 1];
  assertEq(cardAfterReject.problemKind, "raixis_signin", "liveCall catch(e) must preserve raixis_signin");
  assertEq(cardAfterReject.settingsPane, "account-settings", "liveCall catch(e) must preserve account-settings");

  // E) Live IPC ordering race: request("live") rejects BEFORE late structured turn_error arrives.
  const liveRun2 = tauriListeners.get("island-invoke")();
  await drain(16);
  const raceStream = activeLiveStream;
  rejectLiveReq("请先登录锐识账号");
  await liveRun2;
  const liveFallback = publishedCards[publishedCards.length - 1];
  assertEq(liveFallback.kind, "problem", "live reject shows initial fallback card");
  liveRecv({{ payload: {{
    stream: raceStream, kind: "turn_error", terminal: true,
    code: "auth_expired", problemKind: "raixis_signin", settingsPane: "account-settings",
    text: "请先登录锐识账号",
  }} }});
  const liveUpgraded = publishedCards[publishedCards.length - 1];
  assertEq(liveUpgraded.problemKind, "raixis_signin", "late live turn_error upgrades fallback card to raixis_signin");
  assertEq(liveUpgraded.settingsPane, "account-settings", "late live turn_error upgrades settingsPane");

  // E2) Stale non-session-ending Turn-1 task error must NEVER suppress a subsequent fatal Live disconnect!
  const liveRun3 = tauriListeners.get("island-invoke")();
  await drain(16);
  liveRecv({{ payload: {{ stream: activeLiveStream, kind: "state", on: true }} }});
  liveRecv({{ payload: {{
    stream: activeLiveStream, kind: "turn_error", terminal: true,
    code: "task", problemKind: "retry", settingsPane: "settings",
    text: "找不到按钮",
  }} }});
  assertEq(publishedCards[publishedCards.length - 1].text, "找不到按钮", "Turn-1 task error shown");
  rejectLiveReq("实时连接已断开：网络超时");
  await liveRun3;
  const fatalCard = publishedCards[publishedCards.length - 1];
  assertEq(fatalCard.text, "实时连接已断开：网络超时", "fatal disconnect must replace stale Turn-1 task error");
  assertEq(fatalCard.problemKind, "reconnect", "fatal disconnect must offer reconnect CTA");

  // F) submitTask IPC ordering race (both directions):
  // F1: progress error arrives BEFORE request("task") rejects.
  const task1 = islandApi.submit("打开设置");
  await drain(12);
  progressRecv({{ payload: {{
    journalId: activeTaskJournalId, event: "error", terminal: true,
    code: "auth_expired", problemKind: "raixis_signin", settingsPane: "account-settings",
    text: "登录已过期，请重新登录锐识账号。",
  }} }});
  rejectTaskReq("登录已过期，请重新登录锐识账号。");
  await task1;
  const taskCard1 = publishedCards[publishedCards.length - 1];
  assertEq(taskCard1.problemKind, "raixis_signin", "submitTask preserves pre-reject raixis_signin");
  assertEq(taskCard1.settingsPane, "account-settings", "submitTask preserves pre-reject account-settings");

  // F2: request("task") rejects FIRST (busy flips to false), THEN late progress error arrives for journalId.
  const task2 = islandApi.submit("截图当前屏幕");
  await drain(12);
  const raceJournalId = activeTaskJournalId;
  rejectTaskReq("无法继续捕获所选范围：display unavailable");
  await task2;
  assertEq(islandApi.snapshot().busy, false, "busy is false after submitTask rejects");
  progressRecv({{ payload: {{
    journalId: raceJournalId, event: "error", terminal: true,
    code: "capture_start", problemKind: "needs_target", settingsPane: "privacy-settings",
    text: "无法继续捕获所选范围：display unavailable",
  }} }});
  const taskCard2 = publishedCards[publishedCards.length - 1];
  assertEq(taskCard2.problemKind, "needs_target", "late progress error upgrades fallback task card after busy=false");
  assertEq(taskCard2.settingsPane, "privacy-settings", "late progress error upgrades settingsPane to privacy-settings");

  if (typeof print === "function") print("JS_OK");
  else console.log("JS_OK");
}}).catch((err) => {{
  const detail = (err && (err.message || String(err))) + "\\n" + (err && err.stack || "");
  if (typeof print === "function") print("JS_FAIL: " + detail);
  else console.error("JS_FAIL:", detail);
  if (typeof process !== "undefined") process.exit(1);
  throw err;
}});
"""
    _run_js_probe(tmp_path, "terminal_only_error_probe.js", js_probe)


def test_windows_island_drag_parity_anchor_clamp_snap_and_typing_disable(tmp_path: Path):
    """CAP-UX-04.windows (#419): centerX+topInset by stable display ID, live clamp, 8pt snap-back, typing disables drag."""
    main_rs = _read(TAURI_SRC / "main.rs")
    island_rs = _read(TAURI_SRC / "island.rs")
    monitor_rs = _read(ROOT / "clients" / "windows" / "src" / "win" / "monitor.rs")
    island_js = _read(UI_DIR / "island.js")
    i18n_js = _read(UI_DIR / "i18n.js")

    # 1) Rust main.rs, island.rs & monitor.rs implement full macOS IslandPlacement & symmetric Drive drag safety.
    assert "struct IslandOffset" in main_rs
    assert "centerX" in main_rs and "topInset" in main_rs
    assert "ISLAND_SNAP_THRESHOLD_PT" in main_rs
    assert "DISPLAY_DEVICE_ACTIVE" in main_rs
    assert "fn select_active_monitor_device_id(" in main_rs
    assert "fn normalize_display_key(" in main_rs
    assert "fn compute_island_offset(" in main_rs
    assert "fn island_frame_for_offset(" in main_rs
    assert "fn parse_island_positions(" in main_rs
    assert "island::is_dragging()" in main_rs
    assert "GetAsyncKeyState" not in main_rs
    assert "schedule_save_island_positions" not in main_rs
    assert "ISLAND_POS_SAVE_PENDING" not in main_rs

    assert "WM_ENTERSIZEMOVE" in island_rs
    assert "WM_MOVING" in island_rs
    assert "return LRESULT(1);" in island_rs
    assert "WM_EXITSIZEMOVE" in island_rs
    assert "WM_SETTINGCHANGE" in island_rs
    assert "SPI_SETWORKAREA" in island_rs
    assert "freefall_windows::win::monitor::set_island_dragging" in island_rs

    assert "static ISLAND_DRAGGING: AtomicBool" in monitor_rs
    assert "pub fn set_island_dragging(" in monitor_rs
    assert "fn should_exempt_own_mouse_event(" in monitor_rs

    # 2) JS probe verifies typing/draft phases disable data-tauri-drag-region and dblclick reset,
    #    and exiting typing cleanly re-enables both (JSC + Node 24 compatible).
    js_probe = f"""
const i18nSrc = {json.dumps(i18n_js)};
const islandSrc = {json.dumps(island_js)};
const assertEq = (a, b, msg) => {{
  if (JSON.stringify(a) !== JSON.stringify(b)) {{
    throw new Error((msg || "assertEq") + ": " + JSON.stringify(a) + " !== " + JSON.stringify(b));
  }}
}};
const noopCtx2d = new Proxy({{}}, {{ get: () => () => {{}} }});
const mkEl = (id) => {{
  const attrs = new Map();
  const evs = new Map();
  const el = {{
    id, hidden: false, disabled: false, textContent: "", title: "", value: "",
    innerHTML: "", dataset: {{}}, children: [], style: {{ setProperty(){{}}, removeProperty(){{}} }},
    classList: {{ toggle(){{}}, add(){{}}, remove(){{}}, contains(){{ return false; }} }},
    setAttribute(k, v) {{ attrs.set(k, String(v)); }},
    removeAttribute(k) {{ attrs.delete(k); }},
    hasAttribute(k) {{ return attrs.has(k); }},
    getAttribute(k) {{ return attrs.has(k) ? attrs.get(k) : null; }},
    addEventListener(name, fn) {{
      if (!evs.has(name)) evs.set(name, []);
      evs.get(name).push(fn);
    }},
    dispatch(name, ev) {{
      for (const fn of (evs.get(name) || [])) fn(ev);
    }},
    append(){{}}, remove(){{}}, replaceChildren(){{}},
    matches(){{ return false; }},
    querySelector(){{ return null; }},
    querySelectorAll(){{ return []; }},
    getBoundingClientRect(){{ return {{ width: 40, height: 24, right: 320, bottom: 56 }}; }},
    getContext(){{ return noopCtx2d; }},
    contains(){{ return false; }},
  }};
  return el;
}};
const els = {{}};
for (const id of [
  "pill","caption","editor","prompt","sendCommand","keyboard","mic","more","stop",
  "starters","foldIsland","voiceSignal","wave","islandMenu","islandStage"
]) els[id] = mkEl(id);
els.voiceSignal.parentElement = els.pill;
els.voiceSignal.firstElementChild = mkEl("voiceCanvas");
const headline = mkEl("headline"), head = mkEl("head"), sub = mkEl("sub");
for (const el of [els.voiceSignal, els.caption, headline, head, sub]) {{
  el.setAttribute("data-tauri-drag-region", "");
}}
els.caption.querySelector = (sel) => (
  sel === ".headline" ? headline : sel === "strong" ? head : sel === "small" ? sub : null
);
els.caption.lastElementChild = sub;
els.wave.querySelectorAll = () => [];

const panelCalls = [];
const env = {{
  $: (id) => els[id] || (els[id] = mkEl(id)),
  panel: (action) => {{ panelCalls.push(action); return Promise.resolve(); }},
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
  __TAURI__: {{ core: {{ invoke: () => Promise.resolve() }}, event: {{ listen: () => Promise.resolve(() => {{}}) }} }},
}};
for (const [k, v] of Object.entries(env)) {{
  Object.defineProperty(globalThis, k, {{ value: v, configurable: true, writable: true }});
}}
Object.defineProperty(globalThis, "window", {{ value: globalThis, configurable: true, writable: true }});
new Function(i18nSrc)();
const {{ createIslandView }} = new Function(islandSrc + "\\nreturn {{ createIslandView }};")();

let state = {{
  p: {{ mode: "drive", speech: "raixis-live", uiLanguage: "zh-Hans", voiceShortcut: "LeftShift+Z", taskShortcut: "LeftShift+X" }},
  live: {{ connected: true, muted: false, working: false, planning: false }},
  editing: false, busy: false, cancelling: false, recording: null, approval: "", card: null,
  pausedByIdleSilence: false, listeningPaused: false, liveConfirmationNote: false,
}};
const view = createIslandView({{
  snapshot: () => state,
  edit(){{}}, send(){{}}, submit(){{}}, pause(){{}}, stopTask(){{}}, changeMode(){{}}, close(){{}},
}});

// 1) Listening phase: drag region enabled & double-click resets position.
view.render();
assertEq(els.pill.dataset.phase, "listening", "listening phase");
assertEq(els.pill.dataset.dragDisabled, "0", "drag enabled when not typing");
for (const el of [els.voiceSignal, els.caption, headline, head, sub]) {{
  assertEq(el.hasAttribute("data-tauri-drag-region"), true, el.id + " draggable in listening");
}}
els.caption.dispatch("dblclick", {{ isTrusted: true }});
assertEq(panelCalls[panelCalls.length - 1], "reset-island-position", "dblclick resets when not typing");

// 2) Typing phase (unified): drag region removed & double-click suppressed.
panelCalls.length = 0;
state.editing = true;
view.render();
assertEq(els.pill.dataset.phase, "typing", "typing phase");
assertEq(els.pill.dataset.dragDisabled, "1", "drag disabled during typing");
for (const el of [els.voiceSignal, els.caption, headline, head, sub]) {{
  assertEq(el.hasAttribute("data-tauri-drag-region"), false, el.id + " not draggable in typing");
}}
els.caption.dispatch("dblclick", {{ isTrusted: true }});
els.voiceSignal.dispatch("dblclick", {{ isTrusted: true }});
assertEq(panelCalls.length, 0, "dblclick must not reset during typing");

// 3) Draft phase (non-unified): drag region also removed & double-click suppressed.
state.p.speech = "local";
state.live = null;
view.render();
assertEq(els.pill.dataset.phase, "draft", "draft phase");
assertEq(els.pill.dataset.dragDisabled, "1", "drag disabled during draft");
for (const el of [els.voiceSignal, els.caption, headline, head, sub]) {{
  assertEq(el.hasAttribute("data-tauri-drag-region"), false, el.id + " not draggable in draft");
}}
els.voiceSignal.dispatch("dblclick", {{ isTrusted: true }});
assertEq(panelCalls.length, 0, "dblclick must not reset during draft");

// 4) Exiting typing cleanly restores drag region and double-click reset.
state.editing = false;
view.render();
assertEq(els.pill.dataset.phase, "ready", "ready phase");
assertEq(els.pill.dataset.dragDisabled, "0", "drag re-enabled after exiting typing");
for (const el of [els.voiceSignal, els.caption, headline, head, sub]) {{
  assertEq(el.hasAttribute("data-tauri-drag-region"), true, el.id + " restored after typing");
}}
els.caption.dispatch("dblclick", {{ isTrusted: true }});
assertEq(panelCalls[panelCalls.length - 1], "reset-island-position", "dblclick reset restored");

if (typeof print === "function") print("JS_OK");
else console.log("JS_OK");
"""
    _run_js_probe(tmp_path, "island_drag_typing_probe.js", js_probe)


def test_readme_canonical_naming_default_drive_mode_and_no_snowflake_freeze():
    """#871: README.md and README.zh-CN.md satisfy README-01 (ADR 0004), README-02 (ADR 0003) and current UX."""
    en = _read(ROOT / "README.md")
    zh = _read(ROOT / "README.zh-CN.md")
    banned = "sky" + "dive"

    assert banned not in en.lower(), "README.md must contain zero banned legacy product identity (ADR 0004)"
    assert banned not in zh.lower(), "README.zh-CN.md must contain zero banned legacy product identity (ADR 0004)"

    assert "defaults to silent **Background**" not in en
    assert "defaults to silent Background" not in en
    assert "默认后台静默执行" not in zh
    assert "defaults to **Foreground (Drive)**" in en or "Defaults to <b>Foreground (Drive)</b>" in en
    assert "默认 **前台（Drive）**" in zh or "默认 <b>前台（Drive）</b>" in zh

    # Stale snowflake freeze copy retired in favor of Pause listening / 暂停聆听.
    assert "冻结监听" not in zh
    assert "snowflake" not in en.lower()


def test_windows_retires_pointer_vfx_while_preserving_screen_under_pointer_and_annotations(tmp_path: Path):
    """Windows retires its animated action-execution pointer VFX while keeping target='pointer' and #drawingOn annotations.

    macOS does not render animated action-execution glass-cursor/wake/ripple VFX (its `showBuddy`
    toggle only gates static `LandingPointer` previews on non-direct safety checks and `point`
    annotations). Windows has no `LandingPointer` preview and already gates screen annotations
    via `#drawingOn`, so Windows removes `#pointer` because it only gated that retired execution VFX.
    """
    index_html = _read(UI_DIR / "index.html")
    app_js = _read(UI_DIR / "app.js")
    i18n_js = _read(UI_DIR / "i18n.js")
    session_host_rs = _read(TAURI_SRC / "session_host.rs")

    # 1) Settings HTML and i18n remove the Windows-only execution-VFX pointer setting
    #    while keeping single-screen "Screen under pointer" and Screen Annotations intact.
    assert 'id="pointer"' not in index_html
    assert "桌面指示器" not in index_html
    assert "操作时显示落点光标" not in index_html
    assert 'id="drawingOn"' in index_html

    assert '"桌面指示器"' not in i18n_js
    assert '"操作时显示落点光标"' not in i18n_js
    assert '"开始共享时鼠标所在屏幕": "Screen under pointer"' in i18n_js
    assert '"在所选屏幕内后台操作，鼠标留给你。"' in i18n_js

    # 2) app.js defaults pointer to false, drops #pointer binding, strips pointer/pointer_visual,
    #    and preserves target="pointer".
    assert "pointer:true" not in app_js
    assert "pointer:false" in app_js
    assert '$("pointer")' not in app_js
    assert '"read","pointer"' not in app_js
    assert '"pointer","tolerance"' not in app_js
    assert 'target:"pointer"' in app_js
    assert "delete p.pointer_visual;" in app_js
    assert '"pointer_visual" in legacyPrefs' in app_js

    # 3) Rust session_host enforces pointer_visual = false even for legacy req["pointer"] = true /
    #    "pointer_visual": true payloads, drops dead SessionKey.pointer_visual plumbing, and keeps
    #    target="pointer" screen selection and drawingOn annotations intact.
    assert 'req["pointer"]' not in session_host_rs
    assert "fn pointer_visual_for_request(_req: &Value) -> bool {\n    false\n}" in session_host_rs
    session_key_block = session_host_rs.split("struct SessionKey {", 1)[1].split("fn seed_direct_for(", 1)[0]
    assert "pointer_visual" not in session_key_block
    ensure_block = session_host_rs.split("fn ensure_connected_session_coded<'a>(", 1)[1].split(
        "fn verify_disclosure(", 1
    )[0]
    assert "let pointer_visual = pointer_visual_for_request(req);" in ensure_block
    assert "cfg.pointer_visual = pointer_visual;" in ensure_block
    assert 'let target = req["target"].as_str().unwrap_or("pointer");' in session_host_rs
    assert 'let drawing_on = req["drawingOn"].as_bool().unwrap_or(true);' in ensure_block
    assert "struct CountingOverlay" in session_host_rs
    assert "begin_pointer.load(Ordering::Relaxed), 0" in session_host_rs
    assert "finish_pointer.load(Ordering::Relaxed), 0" in session_host_rs
    assert "draw.load(Ordering::Relaxed), 1" in session_host_rs

    # 4) Execute real JS behavioral assertions against app.js (JSC + Node compatible)
    #    covering both Official (`prefs`) and OSS (`prefs-oss`) builds plus `pointer_visual`.
    js_probe = f"""
const src = {json.dumps(app_js)};
const assertEq = (a, b, msg) => {{
  if (JSON.stringify(a) !== JSON.stringify(b)) {{
    throw new Error((msg || "assertEq") + ": " + JSON.stringify(a) + " !== " + JSON.stringify(b));
  }}
}};

function bootApp(isOfficial) {{
  const storageMap = new Map();
  const listeners = new Map();
  const els = {{}};
  const mkEl = (id) => ({{
    id, hidden: false, disabled: false, value: "", textContent: "", innerHTML: "", title: "",
    dataset: {{}}, style: {{ setProperty(){{}} }},
    classList: {{ toggle(){{}}, add(){{}}, remove(){{}}, contains(){{ return false; }} }},
    setAttribute(){{}}, addEventListener(){{}}, focus(){{}}, blur(){{}},
    setCustomValidity(){{}}, reportValidity(){{}},
    closest(){{ return els.pill || (els.pill = mkEl("pill")); }},
    querySelector(){{ return els[id + "_child"] || (els[id + "_child"] = mkEl(id + "_child")); }},
    querySelectorAll(){{ return []; }},
    replaceChildren(){{}},
    getClientRects(){{ return []; }},
    firstElementChild: {{ textContent: "", append(){{}} }},
    lastElementChild: {{ textContent: "" }},
  }});
  for (const id of ["caption","prompt","editor","destination","keyboard","mic","more","stop","voiceSignal","surfaceSlot","pill"]) {{
    els[id] = mkEl(id);
  }}
  const localStorage = {{
    getItem: (k) => storageMap.has(k) ? storageMap.get(k) : null,
    setItem: (k, v) => storageMap.set(k, String(v)),
    removeItem: (k) => storageMap.delete(k),
  }};
  const addEventListener = (name, fn) => {{
    if (!listeners.has(name)) listeners.set(name, []);
    listeners.get(name).push(fn);
  }};
  const __TAURI__ = {{
    core: {{
      invoke: (name) => {{
        if (name === "official_build") return Promise.resolve(isOfficial);
        return Promise.resolve();
      }},
    }},
    event: {{
      listen: () => Promise.resolve(() => {{}}),
    }},
  }};
  const document = {{
    hidden: false,
    body: mkEl("body"),
    getElementById: (id) => (id === "settings" ? null : (els[id] || (els[id] = mkEl(id)))),
    querySelector: () => null,
    createElement: (tag) => mkEl(tag),
  }};
  const window = {{
    __TAURI__, localStorage, addEventListener, document,
    speechSynthesis: {{ getVoices: () => [], cancel(){{}} }},
    performance: {{ now: () => 0 }},
    navigator: {{ mediaDevices: {{}} }},
    requestAnimationFrame: () => 0,
    setTimeout: () => 1,
    clearTimeout: () => {{}},
    setInterval: () => 1,
    clearInterval: () => {{}},
    createIslandView: () => ({{
      render(){{}}, status(){{}}, wake(){{}}, hideMenu(){{}}, volume(){{}}, markDone(){{}}, completed(){{}}, expand(){{}}, dismiss(){{}},
    }}),
  }};
  for (const [k, v] of Object.entries(window)) {{
    Object.defineProperty(globalThis, k, {{ value: v, configurable: true, writable: true }});
  }}
  Object.defineProperty(globalThis, "window", {{ value: window, configurable: true, writable: true }});
  const api = new Function(src + "\\nreturn {{ defaults, prefs, sessionOptions, prefKey }};")();
  return {{ api, localStorage }};
}}

const drain = (n = 8) => new Promise((r) => {{
  let i = 0;
  const step = () => (++i < n ? Promise.resolve().then(step) : r());
  step();
}});

Promise.resolve().then(async () => {{
  for (const [label, isOfficial, expectedKey, provider] of [
    ["official", true, "prefs", "raixis"],
    ["oss", false, "prefs-oss", "ollama"],
  ]) {{
    const {{ api, localStorage }} = bootApp(isOfficial);
    await drain(8);
    assertEq(api.prefKey(), expectedKey, label + " prefKey");
    assertEq(api.defaults.pointer, false, label + " defaults.pointer must be false");
    assertEq(api.defaults.target, "pointer", label + " defaults.target must stay pointer");
    assertEq(api.defaults.drawingOn, true, label + " defaults.drawingOn must stay true");

    const legacyRaw = JSON.stringify({{
      mode: "drive",
      provider,
      scope: "screen",
      target: "pointer",
      pointer: true,
      pointer_visual: true,
      drawingOn: true,
    }});
    localStorage.setItem(expectedKey, legacyRaw);
    const migrated = api.prefs();
    assertEq(migrated.pointer, false, label + " prefs() must force legacy pointer:true to false");
    assertEq("pointer_visual" in migrated, false, label + " prefs() must strip legacy pointer_visual");
    assertEq(migrated.target, "pointer", label + " prefs() must preserve target='pointer'");
    assertEq(migrated.drawingOn, true, label + " prefs() must preserve drawingOn");

    for (const op of ["task", "live", "voice"]) {{
      const fromRaw = api.sessionOptions({{
        mode: "drive",
        provider,
        scope: "screen",
        target: "pointer",
        pointer: true,
        pointer_visual: true,
        drawingOn: true,
      }}, op);
      assertEq("pointer" in fromRaw, false, label + " sessionOptions(" + op + ") must omit legacy pointer");
      assertEq("pointer_visual" in fromRaw, false, label + " sessionOptions(" + op + ") must omit legacy pointer_visual");
      assertEq(fromRaw.target, "pointer", label + " sessionOptions(" + op + ") must preserve target='pointer'");
      assertEq(fromRaw.drawingOn, true, label + " sessionOptions(" + op + ") must preserve drawingOn");

      const fromPrefs = api.sessionOptions(migrated, op);
      assertEq("pointer" in fromPrefs, false, label + " sessionOptions(prefs, " + op + ") must omit pointer");
      assertEq("pointer_visual" in fromPrefs, false, label + " sessionOptions(prefs, " + op + ") must omit pointer_visual");
      assertEq(fromPrefs.target, "pointer", label + " sessionOptions(prefs, " + op + ") must preserve target='pointer'");
    }}
  }}

  if (typeof print === "function") print("JS_OK");
  else console.log("JS_OK");
}}).catch((err) => {{
  const detail = (err && (err.message || String(err))) + "\\n" + (err && err.stack || "");
  if (typeof print === "function") print("JS_FAIL: " + detail);
  else console.error("JS_FAIL:", detail);
  if (typeof process !== "undefined") process.exit(1);
  throw err;
}});
"""
    _run_js_probe(tmp_path, "retire_pointer_vfx_probe.js", js_probe)
