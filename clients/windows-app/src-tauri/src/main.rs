#![windows_subsystem = "windows"]

mod answer;
mod brain_manager;
mod confirmation;
mod desktop_enum;
mod endpoint_integrity;
mod funnel;
mod island;
mod journal;
mod live_mic;
mod session_host;
mod session_lock;
mod storage;
mod update_cleanup;
mod voice_shortcut;

use freefall_windows::draw as native_draw;
use freefall_windows::spawn_breakaway_with;
use freefall_windows::win::audio as native_audio;
use freefall_windows::win::overlay as native_overlay;
#[cfg(test)]
use freefall_windows::{CREATE_BREAKAWAY_FROM_JOB, ERROR_ACCESS_DENIED};
use update_cleanup::ensure_upgrade_version;
#[cfg(test)]
use update_cleanup::parse_semver3;

use serde_json::{Value, json};
use std::{
    collections::{HashMap, VecDeque},
    io::{BufRead, BufReader, Write},
    os::windows::io::AsRawHandle,
    os::windows::process::CommandExt,
    path::PathBuf,
    process::{Child, ChildStdin, Command, Stdio},
    sync::atomic::{AtomicBool, AtomicU64, Ordering},
    sync::{Arc, Condvar, Mutex},
    time::Duration,
};
use tauri::{
    AppHandle, Emitter, Manager, WebviewUrl, WebviewWindow, WebviewWindowBuilder,
    menu::{Menu, MenuBuilder, MenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};

#[derive(Default)]
struct Running(Mutex<Option<ChildStdin>>);

impl Running {
    // The bridge writer holds this lock through write + flush. Leave a contended
    // pipe to notify_stop's bounded retry instead of waiting on the caller.
    fn may_have_child(&self) -> bool {
        match self.0.try_lock() {
            Ok(slot) => slot.is_some(),
            Err(std::sync::TryLockError::Poisoned(err)) => err.into_inner().is_some(),
            Err(std::sync::TryLockError::WouldBlock) => true,
        }
    }
}

// Covers island-side microphone acquisition before a native session starts.
// Like the session host, this flag lives for one application process only.
#[derive(Default)]
struct IslandActivity(AtomicBool);

const TRAY_ID: &str = "stardive-tray";
static PROGRAMMATIC_ISLAND_MOVE: AtomicBool = AtomicBool::new(false);
static PROGRAMMATIC_PINNED_MOVE: AtomicBool = AtomicBool::new(false);
static LAST_ISLAND_WAKE_MS: AtomicU64 = AtomicU64::new(0);
static MAIN_THREAD_ID: std::sync::atomic::AtomicU32 = std::sync::atomic::AtomicU32::new(0);
static START_MONO: std::sync::OnceLock<std::time::Instant> = std::sync::OnceLock::new();

fn current_tid() -> u32 {
    // SAFETY: read-only Win32 thread ID query.
    unsafe { windows::Win32::System::Threading::GetCurrentThreadId() }
}

fn mono_ms() -> u64 {
    START_MONO.get_or_init(std::time::Instant::now).elapsed().as_millis() as u64
}

#[derive(Clone, PartialEq, Eq)]
struct TrayState {
    lang: String,
    live: bool,
    muted: bool,
    busy: bool,
    paused_unified: bool,
    update_available: bool,
    tooltip: String,
}

impl Default for TrayState {
    fn default() -> Self {
        Self {
            lang: "zh-Hans".into(),
            live: false,
            muted: false,
            busy: false,
            paused_unified: false,
            update_available: false,
            tooltip: "StarDive".into(),
        }
    }
}

#[derive(Default)]
struct TrayStore(Mutex<TrayState>);

#[derive(Default)]
struct UpdatePromptState {
    payload: Option<Value>,
    creating: bool,
    closing: bool,
}

#[derive(Default)]
struct UpdatePromptStore(Mutex<UpdatePromptState>);

const DEFAULT_ISLAND_TOP_INSET: f64 = 5.0;
const ISLAND_SNAP_THRESHOLD_PT: f64 = 8.0;

#[derive(Debug, Clone, Copy, PartialEq)]
struct IslandOffset {
    center_x: f64,
    top_inset: f64,
}

#[derive(Default)]
struct IslandPositions(Mutex<HashMap<String, IslandOffset>>);

#[allow(dead_code)]
#[repr(C)]
struct DisplayDeviceW {
    cb: u32,
    device_name: [u16; 32],
    device_string: [u16; 128],
    state_flags: u32,
    device_id: [u16; 128],
    device_key: [u16; 128],
}

const DISPLAY_DEVICE_ACTIVE: u32 = 0x0000_0001;
const EDD_GET_DEVICE_INTERFACE_NAME: u32 = 0x0000_0001;

#[link(name = "user32")]
unsafe extern "system" {
    fn EnumDisplayDevicesW(
        lp_device: *const u16,
        i_dev_num: u32,
        lp_display_device: *mut DisplayDeviceW,
        dw_flags: u32,
    ) -> i32;
}

fn utf16z_to_string(buf: &[u16]) -> String {
    let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
    String::from_utf16_lossy(&buf[..end]).trim().to_string()
}

fn select_active_monitor_device_id(candidates: &[(u32, String)]) -> Option<String> {
    candidates
        .iter()
        .find(|(flags, id)| (flags & DISPLAY_DEVICE_ACTIVE) != 0 && !id.trim().is_empty())
        .or_else(|| candidates.iter().find(|(_, id)| !id.trim().is_empty()))
        .map(|(_, id)| id.trim().to_string())
}

fn query_monitor_device_id(device_name: &str) -> Option<String> {
    let trimmed = device_name.trim();
    if trimmed.is_empty() {
        return None;
    }
    let wide: Vec<u16> = trimmed.encode_utf16().chain(std::iter::once(0)).collect();
    // Try stable PnP/EDID interface name first, then fall back to hardware PnP ID.
    for flags in [EDD_GET_DEVICE_INTERFACE_NAME, 0u32] {
        let mut candidates: Vec<(u32, String)> = Vec::new();
        for i_dev_num in 0u32..16 {
            let mut dd = DisplayDeviceW {
                cb: std::mem::size_of::<DisplayDeviceW>() as u32,
                device_name: [0; 32],
                device_string: [0; 128],
                state_flags: 0,
                device_id: [0; 128],
                device_key: [0; 128],
            };
            // SAFETY: `wide` is NUL-terminated UTF-16 and `dd.cb` equals `sizeof(DISPLAY_DEVICEW)`.
            if unsafe { EnumDisplayDevicesW(wide.as_ptr(), i_dev_num, &mut dd, flags) } == 0 {
                break;
            }
            let id = utf16z_to_string(&dd.device_id);
            if !id.is_empty() {
                candidates.push((dd.state_flags, id));
            }
        }
        if let Some(selected) = select_active_monitor_device_id(&candidates) {
            return Some(selected);
        }
    }
    None
}

fn normalize_display_key(device_id: Option<&str>, device_name: Option<&str>, fallback_area: [i32; 4]) -> String {
    if let Some(id) = device_id.map(str::trim).filter(|s| !s.is_empty()) {
        return format!("id:{id}");
    }
    if let Some(name) = device_name.map(str::trim).filter(|s| !s.is_empty()) {
        return format!("dev:{name}");
    }
    format!(
        "area:{}:{}:{}:{}",
        fallback_area[0], fallback_area[1], fallback_area[2], fallback_area[3]
    )
}

fn normalized_scale(scale: f64) -> f64 {
    if scale.is_finite() && scale > 0.0 { scale } else { 1.0 }
}

fn clamp_rect_to_work_area(area: [i32; 4], x: i32, y: i32, width: i32, height: i32) -> (i32, i32) {
    let [left, top, aw, ah] = area;
    let min_x = left;
    let max_x = (left + aw - width).max(min_x);
    let min_y = top;
    let max_y = (top + ah - height).max(min_y);
    (x.clamp(min_x, max_x), y.clamp(min_y, max_y))
}

fn island_frame_for_offset(
    area: [i32; 4],
    scale: f64,
    width: i32,
    height: i32,
    offset: Option<IslandOffset>,
) -> (i32, i32) {
    let s = normalized_scale(scale);
    let off = offset.unwrap_or(IslandOffset {
        center_x: 0.0,
        top_inset: DEFAULT_ISLAND_TOP_INSET,
    });
    let [left, top, aw, _ah] = area;
    let raw_x = (f64::from(left) + f64::from(aw) / 2.0 + off.center_x * s - f64::from(width) / 2.0).round() as i32;
    let raw_y = (f64::from(top) + off.top_inset * s).round() as i32;
    clamp_rect_to_work_area(area, raw_x, raw_y, width, height)
}

/// Compute logical `{ centerX, topInset }` offset relative to a monitor's live work area.
/// Returns `None` when within `ISLAND_SNAP_THRESHOLD_PT` (8pt logical) of default top-center
/// (matching macOS `IslandPlacement.save`), triggering snap-back and override removal.
fn compute_island_offset(area: [i32; 4], scale: f64, x: i32, y: i32, width: i32, height: i32) -> Option<IslandOffset> {
    let s = normalized_scale(scale);
    let (cx, cy) = clamp_rect_to_work_area(area, x, y, width, height);
    let [left, top, aw, _ah] = area;
    let mid_x = f64::from(cx) + f64::from(width) / 2.0;
    let area_mid_x = f64::from(left) + f64::from(aw) / 2.0;
    let center_x = ((mid_x - area_mid_x) / s).round();
    let top_inset = (f64::from(cy - top) / s).round();
    if center_x.abs() <= ISLAND_SNAP_THRESHOLD_PT
        && (top_inset - DEFAULT_ISLAND_TOP_INSET).abs() <= ISLAND_SNAP_THRESHOLD_PT
    {
        None
    } else {
        Some(IslandOffset { center_x, top_inset })
    }
}

fn parse_island_positions(raw: &str) -> HashMap<String, IslandOffset> {
    let Ok(Value::Object(map)) = serde_json::from_str::<Value>(raw) else {
        return HashMap::new();
    };
    let mut out = HashMap::new();
    for (key, val) in map {
        if key.trim().is_empty() {
            continue;
        }
        let Some(obj) = val.as_object() else {
            // Gracefully skip legacy `[i32; 2]` pixel arrays or malformed entries without failing startup.
            continue;
        };
        let cx = obj.get("centerX").or_else(|| obj.get("cx")).and_then(Value::as_f64);
        let top = obj.get("topInset").or_else(|| obj.get("top")).and_then(Value::as_f64);
        if let (Some(center_x), Some(top_inset)) = (cx, top)
            && center_x.is_finite()
            && top_inset.is_finite()
        {
            out.insert(key, IslandOffset { center_x, top_inset });
        }
    }
    out
}

fn serialize_island_positions(map: &HashMap<String, IslandOffset>) -> Result<String, serde_json::Error> {
    let mut root = serde_json::Map::new();
    for (key, off) in map {
        root.insert(
            key.clone(),
            json!({
                "centerX": off.center_x,
                "topInset": off.top_inset,
            }),
        );
    }
    serde_json::to_string(&Value::Object(root))
}

#[derive(Default)]
struct PinnedDragPos(Mutex<Option<(i32, i32)>>);

pub(crate) fn set_pinned_pos_programmatic(pinned: &WebviewWindow, x: i32, y: i32) {
    PROGRAMMATIC_PINNED_MOVE.store(true, Ordering::Release);
    let _ = island::set_pos_no_activate(pinned, x, y);
    PROGRAMMATIC_PINNED_MOVE.store(false, Ordering::Release);
}

fn set_pinned_bounds_programmatic(pinned: &WebviewWindow, x: i32, y: i32, w: i32, h: i32) {
    PROGRAMMATIC_PINNED_MOVE.store(true, Ordering::Release);
    let _ = island::set_bounds_no_activate(pinned, x, y, w, h);
    PROGRAMMATIC_PINNED_MOVE.store(false, Ordering::Release);
}

fn monitor_containing_point(window: &tauri::Window, x: i32, y: i32) -> Option<tauri::Monitor> {
    if let Ok(monitors) = window.available_monitors() {
        for m in monitors {
            let pos = m.position();
            let size = m.size();
            if x >= pos.x && x < pos.x + size.width as i32 && y >= pos.y && y < pos.y + size.height as i32 {
                return Some(m);
            }
        }
    }
    None
}

fn island_positions_path() -> Option<PathBuf> {
    service_home_dir().map(|home| home.join(".stardive").join("island-pos.json"))
}

fn load_island_positions() -> HashMap<String, IslandOffset> {
    let Some(path) = island_positions_path() else {
        return HashMap::new();
    };
    let Ok(raw) = std::fs::read_to_string(path) else {
        return HashMap::new();
    };
    parse_island_positions(&raw)
}

fn save_island_positions(map: &HashMap<String, IslandOffset>) {
    let Some(path) = island_positions_path() else {
        return;
    };
    if let Some(parent) = path.parent() {
        let _ = std::fs::create_dir_all(parent);
    }
    if let Ok(text) = serialize_island_positions(map) {
        let _ = std::fs::write(path, text);
    }
}

fn monitor_work_area(m: &tauri::Monitor) -> [i32; 4] {
    let area = m.work_area();
    [
        area.position.x,
        area.position.y,
        area.size.width as i32,
        area.size.height as i32,
    ]
}

fn monitor_key(m: &tauri::Monitor) -> String {
    let dev_name = m.name().map(String::as_str);
    let dev_id = dev_name.and_then(query_monitor_device_id);
    normalize_display_key(dev_id.as_deref(), dev_name, monitor_work_area(m))
}

fn monitor_at_cursor(island: &WebviewWindow) -> Option<tauri::Monitor> {
    use windows::Win32::{Foundation::POINT, UI::WindowsAndMessaging::GetCursorPos};
    let mut pt = POINT::default();
    // SAFETY: read-only cursor position query.
    let has_pt = unsafe { GetCursorPos(&mut pt).is_ok() };
    if has_pt && let Ok(monitors) = island.available_monitors() {
        for m in monitors {
            let pos = m.position();
            let size = m.size();
            if pt.x >= pos.x && pt.x < pos.x + size.width as i32 && pt.y >= pos.y && pt.y < pos.y + size.height as i32 {
                return Some(m);
            }
        }
    }
    island
        .current_monitor()
        .ok()
        .flatten()
        .or_else(|| island.primary_monitor().ok().flatten())
}

fn place_island_on_monitor(app: &AppHandle, island: &WebviewWindow, monitor: &tauri::Monitor, use_saved: bool) {
    let Ok(size) = island.outer_size() else { return };
    let (w, h) = (size.width as i32, size.height as i32);
    let key = monitor_key(monitor);
    let saved = if use_saved {
        app.state::<IslandPositions>()
            .0
            .lock()
            .ok()
            .and_then(|m| m.get(&key).copied())
    } else {
        None
    };
    let (x, y) = island_frame_for_offset(monitor_work_area(monitor), monitor.scale_factor(), w, h, saved);
    PROGRAMMATIC_ISLAND_MOVE.store(true, Ordering::Release);
    let _ = island::set_pos_no_activate(island, x, y);
    PROGRAMMATIC_ISLAND_MOVE.store(false, Ordering::Release);
    let _ = app.emit_to("island", "island-moved", json!({"custom": saved.is_some()}));
    let _ = answer::position(app);
}

pub(crate) fn reapply_island_placement(app: &AppHandle) {
    if island::is_dragging() {
        return;
    }
    let Some(island) = app.get_webview_window("island") else {
        return;
    };
    if !island::is_hwnd_visible(&island) {
        return;
    }
    let Some(m) = island
        .current_monitor()
        .ok()
        .flatten()
        .or_else(|| island.primary_monitor().ok().flatten())
    else {
        return;
    };
    place_island_on_monitor(app, &island, &m, true);
}

pub(crate) fn finalize_island_drag(app: &AppHandle) {
    if island::is_typing_active() || island::is_dragging() {
        return;
    }
    let Some(island) = app.get_webview_window("island") else {
        return;
    };
    if !island::is_hwnd_visible(&island) {
        return;
    }
    let (Ok(pos), Ok(size)) = (island.outer_position(), island.outer_size()) else {
        return;
    };
    let (w, h) = (size.width as i32, size.height as i32);
    let target_m = island
        .available_monitors()
        .ok()
        .and_then(|monitors| {
            let cx = pos.x + w / 2;
            let cy = pos.y + h / 2;
            monitors.into_iter().find(|m| {
                let mp = m.position();
                let ms = m.size();
                cx >= mp.x && cx < mp.x + ms.width as i32 && cy >= mp.y && cy < mp.y + ms.height as i32
            })
        })
        .or_else(|| island.current_monitor().ok().flatten())
        .or_else(|| island.primary_monitor().ok().flatten());
    let Some(m) = target_m else { return };
    let area = monitor_work_area(&m);
    let scale = m.scale_factor();
    let key = monitor_key(&m);
    let offset = compute_island_offset(area, scale, pos.x, pos.y, w, h);
    if let Ok(mut map) = app.state::<IslandPositions>().0.lock() {
        match offset {
            Some(off) => {
                map.insert(key, off);
            }
            None => {
                map.remove(&key);
            }
        }
        save_island_positions(&map);
    }
    let (tx, ty) = island_frame_for_offset(area, scale, w, h, offset);
    if tx != pos.x || ty != pos.y {
        PROGRAMMATIC_ISLAND_MOVE.store(true, Ordering::Release);
        let _ = island::set_pos_no_activate(&island, tx, ty);
        PROGRAMMATIC_ISLAND_MOVE.store(false, Ordering::Release);
    }
    let _ = app.emit_to("island", "island-moved", json!({"custom": offset.is_some()}));
    let _ = answer::position(app);
}

fn wake_island_on_ui_thread(app: &AppHandle, emit_wake: bool) {
    if is_shutting_down() {
        return;
    }
    let Some(island) = app.get_webview_window("island") else {
        return;
    };
    LAST_ISLAND_WAKE_MS.store(mono_ms(), Ordering::Release);
    let was_visible = island::is_hwnd_visible(&island);
    if !was_visible {
        if let Some(m) = monitor_at_cursor(&island) {
            place_island_on_monitor(app, &island, &m, true);
        }
        let _ = island::show_no_activate(&island);
        let _ = app.emit_to("main", "island-opened", ());
    }
    if emit_wake {
        let _ = app.emit_to("island", "island-wake", ());
    }
}

pub(crate) fn wake_island_no_activate(app: &AppHandle, emit_wake: bool) {
    if is_shutting_down() {
        return;
    }
    let main_tid = MAIN_THREAD_ID.load(Ordering::Acquire);
    if main_tid == 0 || current_tid() == main_tid {
        wake_island_on_ui_thread(app, emit_wake);
        return;
    }
    // Off-thread caller (e.g. WH_KEYBOARD_LL shortcut dispatch or SessionHost worker):
    // marshal synchronously onto the main UI thread so the HWND is guaranteed visible
    // before `voice-toggle` / `request("live")` executes.
    let app_clone = app.clone();
    let (tx, rx) = std::sync::mpsc::sync_channel::<()>(1);
    if app
        .run_on_main_thread(move || {
            wake_island_on_ui_thread(&app_clone, emit_wake);
            let _ = tx.send(());
        })
        .is_ok()
    {
        let _ = rx.recv_timeout(Duration::from_millis(250));
    } else {
        wake_island_on_ui_thread(app, emit_wake);
    }
}

fn hide_island_window(app: &AppHandle, force: bool) {
    if !force {
        // Guard against stale 140 ms fade-out hide IPCs racing a fresh wake/voice-toggle
        // or hiding an active listening/busy/confirming session.
        if mono_ms().saturating_sub(LAST_ISLAND_WAKE_MS.load(Ordering::Acquire)) < 400 {
            return;
        }
        if app
            .state::<TrayStore>()
            .0
            .lock()
            .is_ok_and(|t| (t.live && !t.muted) || t.busy)
        {
            return;
        }
        if app.state::<IslandActivity>().0.load(Ordering::Acquire) || app.state::<session_host::SessionHost>().is_busy()
        {
            return;
        }
    }
    answer::clear_and_hide(app);
    let Some(island) = app.get_webview_window("island") else {
        return;
    };
    island::set_no_activate(&island, true);
    let _ = island::set_click_through(&island, true);
    island::hide_no_activate(&island);
    app.state::<island::FocusTracker>().restore_external_focus(None);
}

pub(crate) fn reposition_pinned_default(app: &AppHandle) {
    let Some(pinned) = app.get_webview_window("pinned") else {
        return;
    };
    if !island::is_hwnd_visible(&pinned) {
        return;
    }
    if let Some((ux, uy)) = app.state::<PinnedDragPos>().0.lock().ok().and_then(|slot| *slot) {
        set_pinned_pos_programmatic(&pinned, ux, uy);
        return;
    }
    let monitor = app
        .get_webview_window("island")
        .and_then(|i| i.current_monitor().ok().flatten())
        .or_else(|| pinned.primary_monitor().ok().flatten());
    let Some(m) = monitor else { return };
    let area = m.work_area();
    let scale = m.scale_factor();
    let width_px = pinned
        .outer_size()
        .map(|s| s.width as i32)
        .unwrap_or_else(|_| (304.0 * scale).round() as i32);
    let margin_x = (16.0 * scale).round() as i32;
    let margin_y = (14.0 * scale).round() as i32;
    set_pinned_pos_programmatic(
        &pinned,
        (area.position.x + area.size.width as i32 - width_px - margin_x).max(area.position.x),
        area.position.y + margin_y,
    );
}

fn reset_island_position(app: &AppHandle) {
    let Some(island) = app.get_webview_window("island") else {
        return;
    };
    let Some(m) = island
        .current_monitor()
        .ok()
        .flatten()
        .or_else(|| island.primary_monitor().ok().flatten())
    else {
        return;
    };
    let key = monitor_key(&m);
    if let Ok(mut map) = app.state::<IslandPositions>().0.lock() {
        map.remove(&key);
        save_island_positions(&map);
    }
    place_island_on_monitor(app, &island, &m, false);
}

fn build_tray_menu(app: &AppHandle, state: &TrayState) -> tauri::Result<Menu<tauri::Wry>> {
    let en = state.lang == "en";
    let t = |zh: &'static str, en_s: &'static str| if en { en_s } else { zh };
    let title = MenuItem::with_id(app, "tray-title", "StarDive", false, None::<&str>)?;
    let history = MenuItem::with_id(app, "history", t("任务记录", "History"), true, None::<&str>)?;
    let wake = MenuItem::with_id(
        app,
        "wake-island",
        t("唤起 Agent Island", "Show Agent Island"),
        true,
        None::<&str>,
    )?;
    let mut builder = MenuBuilder::new(app)
        .item(&title)
        .separator()
        .item(&history)
        .item(&wake);
    if state.live && !state.muted {
        let mute = MenuItem::with_id(
            app,
            "tray-toggle-voice",
            t("静音麦克风", "Mute microphone"),
            true,
            None::<&str>,
        )?;
        builder = builder.item(&mute);
    } else if (state.live && state.muted) || state.paused_unified {
        let unmute = MenuItem::with_id(
            app,
            "tray-toggle-voice",
            t("取消静音", "Unmute microphone"),
            true,
            None::<&str>,
        )?;
        builder = builder.item(&unmute);
    }
    if state.busy {
        let stop_id = if state.live { "stop-task-only" } else { "stop" };
        let stop_item = MenuItem::with_id(app, stop_id, t("停止任务", "Stop Task"), true, None::<&str>)?;
        builder = builder.item(&stop_item);
    }
    let update = MenuItem::with_id(
        app,
        "check-update",
        if state.update_available {
            t("查看更新…", "View Update…")
        } else {
            t("检查更新…", "Check for Updates…")
        },
        true,
        None::<&str>,
    )?;
    let guide = MenuItem::with_id(app, "guide", t("使用指南…", "Quick Guide…"), true, None::<&str>)?;
    let feedback = MenuItem::with_id(app, "feedback", t("反馈与报障…", "Send Feedback…"), true, None::<&str>)?;
    let settings = MenuItem::with_id(app, "settings", t("设置…", "Settings…"), true, None::<&str>)?;
    let quit = MenuItem::with_id(app, "quit", t("退出 StarDive", "Quit StarDive"), true, None::<&str>)?;
    builder
        .item(&update)
        .separator()
        .item(&guide)
        .item(&feedback)
        .item(&settings)
        .item(&quit)
        .build()
}

#[tauri::command]
fn sync_tray_state(app: AppHandle, window: WebviewWindow, state: Value) -> Result<(), String> {
    if !matches!(window.label(), "island" | "main") {
        return Err("拒绝请求".into());
    }
    let next = TrayState {
        lang: if state["lang"].as_str() == Some("en") {
            "en".into()
        } else {
            "zh-Hans".into()
        },
        live: state["live"].as_bool().unwrap_or(false),
        muted: state["muted"].as_bool().unwrap_or(false),
        busy: state["busy"].as_bool().unwrap_or(false),
        paused_unified: state["pausedUnified"].as_bool().unwrap_or(false),
        update_available: state["updateAvailable"].as_bool().unwrap_or(false),
        tooltip: state["tooltip"]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or("StarDive")
            .into(),
    };
    {
        let store = app.state::<TrayStore>();
        let mut guard = store.0.lock().map_err(|_| "托盘不可用")?;
        if *guard == next {
            return Ok(());
        }
        *guard = next.clone();
    }
    if let Some(tray) = app.tray_by_id(TRAY_ID) {
        if let Ok(menu) = build_tray_menu(&app, &next) {
            let _ = tray.set_menu(Some(menu));
        }
        let _ = tray.set_tooltip(Some(&next.tooltip));
    }
    Ok(())
}

#[tauri::command]
fn copy_clipboard_text(window: WebviewWindow, text: String) -> Result<(), String> {
    if !matches!(window.label(), "island" | "main") || text.len() > 131_072 {
        return Err("拒绝请求".into());
    }
    answer::copy_text(&window, &text)
}

#[tauri::command]
fn island_activity(app: AppHandle, window: WebviewWindow, active: Option<bool>) -> Result<bool, String> {
    let activity = app.state::<IslandActivity>();
    match (window.label(), active) {
        ("island", Some(value)) => activity.0.store(value, Ordering::Release),
        ("main", None) => {}
        _ => return Err("拒绝请求".into()),
    }
    Ok(activity.0.load(Ordering::Acquire) || app.state::<session_host::SessionHost>().is_busy())
}

#[derive(Default)]
struct ActiveChild(Mutex<Option<u32>>);

impl ActiveChild {
    fn set(&self, pid: u32) {
        let mut guard = self.0.lock().unwrap_or_else(|e| e.into_inner());
        *guard = Some(pid);
    }

    fn clear_if(&self, pid: u32) {
        let mut guard = self.0.lock().unwrap_or_else(|e| e.into_inner());
        if *guard == Some(pid) {
            *guard = None;
        }
    }

    /// Last-resort kill used only when `Running.0` is stuck behind a full 4 KB pipe
    /// on a hung child during `stop()`, breaking the pipe so the control writer unblocks.
    fn terminate_if_running(&self) {
        let pid = self.0.lock().unwrap_or_else(|e| e.into_inner()).take();
        let Some(pid) = pid else { return };
        use windows::Win32::{
            Foundation::CloseHandle,
            System::Threading::{OpenProcess, PROCESS_TERMINATE, TerminateProcess},
        };
        // SAFETY: terminates only the bridge child PID spawned by this process.
        unsafe {
            if let Ok(proc_h) = OpenProcess(PROCESS_TERMINATE, false, pid) {
                let _ = TerminateProcess(proc_h, 2);
                let _ = CloseHandle(proc_h);
            }
        }
    }
}

/// Process-lifetime Windows Job Object configured with
/// `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK` so
/// managed bridge/service/client child trees exit automatically if
/// `StarDiveDesktop.exe` crashes or exits, while third-party user apps,
/// browsers, and installers can break away via `CREATE_BREAKAWAY_FROM_JOB`.
pub(crate) struct ChildJob(windows::Win32::Foundation::HANDLE);

// SAFETY: Win32 Job Object HANDLEs are thread-safe kernel objects.
unsafe impl Send for ChildJob {}
unsafe impl Sync for ChildJob {}

impl ChildJob {
    pub(crate) fn create() -> Option<Self> {
        use windows::Win32::{
            Foundation::CloseHandle,
            System::JobObjects::{
                CreateJobObjectW, JOB_OBJECT_LIMIT_BREAKAWAY_OK, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
                JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JobObjectExtendedLimitInformation, SetInformationJobObject,
            },
        };
        use windows::core::PCWSTR;
        // SAFETY: creates an unnamed kernel job object owned by `ChildJob`.
        unsafe {
            let job = CreateJobObjectW(None, PCWSTR::null()).ok()?;
            let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK;
            if SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                (&info as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            )
            .is_err()
            {
                let _ = CloseHandle(job);
                return None;
            }
            Some(Self(job))
        }
    }

    pub(crate) fn assign(&self, child: &Child) -> Result<(), i32> {
        use windows::Win32::{Foundation::HANDLE, System::JobObjects::AssignProcessToJobObject};
        let proc_handle = HANDLE(child.as_raw_handle());
        // SAFETY: `self.0` is a valid job handle and `proc_handle` is alive for `child`.
        unsafe { AssignProcessToJobObject(self.0, proc_handle).map_err(|e| e.code().0) }
    }
}

impl Drop for ChildJob {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            // SAFETY: owns the handle created in `create()`.
            unsafe {
                let _ = windows::Win32::Foundation::CloseHandle(self.0);
            }
        }
    }
}

struct ChildJobState(Option<Arc<ChildJob>>);

const BRIDGE_CONTROL_QUEUE_CAP: usize = 64;
#[derive(Default)]
struct BridgeControlQueue {
    control_lines: VecDeque<(u64, String)>,
    control_dropped: u64,
    session_gen: u64,
    session_active: bool,
    closed: bool,
}

impl BridgeControlQueue {
    fn activate_session(&mut self) {
        self.session_gen = self.session_gen.wrapping_add(1);
        self.session_active = true;
        self.control_lines.clear();
        self.control_dropped = 0;
    }

    fn deactivate_session(&mut self) -> u64 {
        self.session_active = false;
        self.session_gen = self.session_gen.wrapping_add(1);
        self.control_lines.clear();
        std::mem::take(&mut self.control_dropped)
    }

    /// Enqueue a high-priority control JSON line for `bridge.py` stdin without
    /// ever blocking on `Running.0` or the 4 KB anonymous pipe.
    /// Returns `(enqueued, overflowed)`.
    fn push_control(&mut self, line: String) -> (bool, bool) {
        if self.closed || !self.session_active {
            return (false, false);
        }
        let mut overflowed = false;
        while self.control_lines.len() >= BRIDGE_CONTROL_QUEUE_CAP {
            self.control_lines.pop_front();
            self.control_dropped = self.control_dropped.saturating_add(1);
            overflowed = true;
        }
        self.control_lines.push_back((self.session_gen, line));
        (true, overflowed)
    }

    fn next_control(&mut self) -> Option<String> {
        while let Some((generation, line)) = self.control_lines.pop_front() {
            if self.session_active && generation == self.session_gen {
                return Some(line);
            }
        }
        None
    }
}

// Login and settings still use a bounded control pipe. Live audio only goes to SessionHost.
fn run_control_worker(queue: Arc<(Mutex<BridgeControlQueue>, Condvar)>, mut write_line: impl FnMut(&str)) {
    let (lock, cv) = &*queue;
    loop {
        let mut q = lock.lock().unwrap_or_else(|e| e.into_inner());
        while q.control_lines.is_empty() && !q.closed {
            q = cv.wait(q).unwrap_or_else(|e| e.into_inner());
        }
        if q.closed {
            return;
        }
        if let Some(line) = q.next_control() {
            drop(q);
            write_line(&line);
        }
    }
}

struct BridgeControlWriter {
    queue: Arc<(Mutex<BridgeControlQueue>, Condvar)>,
    worker: Mutex<Option<std::thread::JoinHandle<()>>>,
}

impl Default for BridgeControlWriter {
    fn default() -> Self {
        Self {
            queue: Arc::new((Mutex::new(BridgeControlQueue::default()), Condvar::new())),
            worker: Mutex::new(None),
        }
    }
}

impl BridgeControlWriter {
    fn ensure_worker(&self, app: &AppHandle) {
        let mut w = self.worker.lock().unwrap_or_else(|e| e.into_inner());
        if w.is_some() {
            return;
        }
        let queue = Arc::clone(&self.queue);
        let app = app.clone();
        if let Ok(handle) = std::thread::Builder::new()
            .name("stardive-bridge-stdin-writer".into())
            .spawn(move || {
                run_control_worker(queue, move |line| {
                    let running = app.state::<Running>();
                    let mut lock = running.0.lock().unwrap_or_else(|e| e.into_inner());
                    if let Some(pipe) = lock.as_mut()
                        && let Err(err) = writeln!(pipe, "{line}").and_then(|()| pipe.flush())
                    {
                        log_bridge_note("WARNING", "bridge_stdin_write", None, err.raw_os_error(), None);
                    }
                });
            })
        {
            *w = Some(handle);
        }
    }

    fn activate_session(&self, app: &AppHandle) {
        self.ensure_worker(app);
        let (lock, cv) = &*self.queue;
        let mut q = lock.lock().unwrap_or_else(|e| e.into_inner());
        q.activate_session();
        cv.notify_all();
    }

    fn deactivate_session(&self) {
        let (lock, cv) = &*self.queue;
        let ctrl_dropped = {
            let mut q = lock.lock().unwrap_or_else(|e| e.into_inner());
            let counts = q.deactivate_session();
            cv.notify_all();
            counts
        };
        if ctrl_dropped > 0 {
            log_bridge_note("WARNING", "control_pipe_dropped", None, None, Some(ctrl_dropped as i64));
        }
    }

    fn push_control(&self, app: &AppHandle, line: String) {
        self.ensure_worker(app);
        let (lock, cv) = &*self.queue;
        let (enqueued, overflowed) = {
            let mut q = lock.lock().unwrap_or_else(|e| e.into_inner());
            let res = q.push_control(line);
            if res.0 {
                cv.notify_one();
            }
            res
        };
        if enqueued && overflowed {
            log_bridge_note("WARNING", "control_pipe_queue_full", None, None, None);
        }
    }

    fn shutdown(&self) {
        let (lock, cv) = &*self.queue;
        {
            let mut q = lock.lock().unwrap_or_else(|e| e.into_inner());
            q.closed = true;
            let _ = q.deactivate_session();
            cv.notify_all();
        }
        if let Ok(mut w) = self.worker.lock()
            && let Some(handle) = w.take()
        {
            let _ = handle.join();
        }
    }
}

impl Drop for BridgeControlWriter {
    fn drop(&mut self) {
        self.shutdown();
    }
}

struct RunningSlotGuard<'a> {
    runtime: &'a Running,
    active_child: &'a ActiveChild,
    control_writer: &'a BridgeControlWriter,
    pid: Option<u32>,
    held_stdin: Option<ChildStdin>,
}

impl Drop for RunningSlotGuard<'_> {
    fn drop(&mut self) {
        drop(self.held_stdin.take());
        if let Some(pid) = self.pid {
            self.control_writer.deactivate_session();
            self.runtime.0.lock().unwrap_or_else(|e| e.into_inner()).take();
            self.active_child.clear_if(pid);
        }
    }
}

#[derive(Default)]
struct NativeMicGate {
    open: Arc<AtomicBool>,
    stream: Mutex<Option<String>>,
}

static ASR_INSTALL: Mutex<()> = Mutex::new(());
static UPDATE_DOWNLOAD: Mutex<()> = Mutex::new(());

// Compiled with the shell. A webview or a runtime environment cannot select the edition.
#[tauri::command]
fn official_build() -> bool {
    option_env!("STARDIVE_EDITION").is_some_and(|v| v.trim().eq_ignore_ascii_case("official"))
}

const MAX_LIVE_TEXT_CHARS: usize = 2000;

fn key_operation(op: &str) -> bool {
    matches!(
        op.split_once('_'),
        Some((
            "ark" | "deepseek" | "bailian" | "openai" | "anthropic" | "gemini" | "openrouter" | "openai-compatible",
            "status" | "save" | "verify" | "remove"
        ))
    )
}

fn is_key_mutation_op(op: &str) -> bool {
    key_operation(op) && (op.ends_with("_save") || op.ends_with("_remove"))
}

fn is_destructive_brain_mutation(op: &str) -> bool {
    matches!(op, "login" | "logout" | "update_apply") || is_key_mutation_op(op)
}

fn check_bridge_op_allowed(op: &str, exclusive_running: bool, task_executing: bool) -> Result<bool, &'static str> {
    let destructive = is_destructive_brain_mutation(op);
    if destructive && (exclusive_running || task_executing) {
        return Err("请先停止当前任务");
    }
    Ok(destructive)
}

fn validate_live_text_payload(stream: &str, text: &str) -> Result<String, &'static str> {
    let trimmed = text.trim();
    if stream.len() != 36 || trimmed.is_empty() || trimmed.chars().count() > MAX_LIVE_TEXT_CHARS {
        return Err("拒绝请求");
    }
    Ok(trimmed.to_string())
}

fn check_live_input_allowed(activate: bool, exclusive_running: bool) -> Result<(), &'static str> {
    if activate && exclusive_running {
        return Err("请先停止当前任务");
    }
    Ok(())
}

fn stop_dispatch_plan(session_active: bool, has_running: bool) -> (bool, bool) {
    (!session_active, !session_active || has_running)
}

fn set_window_capture_excluded(window: &WebviewWindow, exclude: bool) -> bool {
    use windows::Win32::{
        Foundation::HWND,
        UI::WindowsAndMessaging::{SetWindowDisplayAffinity, WDA_EXCLUDEFROMCAPTURE, WDA_NONE},
    };
    let Ok(raw) = window.hwnd() else {
        return false;
    };
    let affinity = if exclude { WDA_EXCLUDEFROMCAPTURE } else { WDA_NONE };
    unsafe { SetWindowDisplayAffinity(HWND(raw.0), affinity).is_ok() }
}

// 设置页和悬浮窗都可能在 setup 注册原生浮层前发来偏好。
#[derive(Default)]
pub(crate) struct OverlayVisibility(pub(crate) AtomicBool);

fn apply_overlay_visibility(app: &AppHandle, visible_to_model: bool) {
    app.state::<OverlayVisibility>()
        .0
        .store(visible_to_model, Ordering::Release);
    sync_overlay_visibility(app);
}

/// Apply capture visibility to StarDive's floating island and native DirectComposition overlay.
/// The Settings (`main`) window intentionally remains capturable for feedback screenshots
/// and remote desktop / streaming sessions.
fn sync_overlay_visibility(app: &AppHandle) -> bool {
    let Some(overlay) = app.try_state::<native_overlay::NativeOverlayService>() else {
        return false;
    };
    let exclude = !app.state::<OverlayVisibility>().0.load(Ordering::Acquire);
    let mut ok = true;
    if let Some(main) = app.get_webview_window("main")
        && island::is_hwnd_visible(&main)
    {
        ok &= set_window_capture_excluded(&main, false);
    }
    if let Some(island) = app.get_webview_window("island") {
        ok &= set_window_capture_excluded(&island, exclude);
    }
    if let Some(pinned) = app.get_webview_window("pinned") {
        ok &= set_window_capture_excluded(&pinned, exclude);
    }
    if let Some(answer) = app.get_webview_window("answer") {
        ok &= set_window_capture_excluded(&answer, exclude);
    }
    overlay.set_exclude_capture(exclude);
    ok
}

fn clear_overlay(app: &AppHandle) {
    if let Some(overlay) = app.try_state::<native_overlay::NativeOverlayService>() {
        overlay.clear();
    }
}

#[tauri::command]
fn set_overlay_visible(app: AppHandle, window: WebviewWindow, visible: bool) -> Result<bool, String> {
    if !matches!(window.label(), "main" | "island") {
        return Err("拒绝请求".into());
    }
    apply_overlay_visibility(&app, visible);
    Ok(visible)
}

#[tauri::command]
fn set_voice_shortcut(window: WebviewWindow, spec: String) -> Result<String, String> {
    if !matches!(window.label(), "main" | "island") {
        return Err("拒绝请求".into());
    }
    voice_shortcut::set_binding(&spec)
}

#[tauri::command]
fn set_task_shortcut(window: WebviewWindow, spec: String) -> Result<String, String> {
    if !matches!(window.label(), "main" | "island") {
        return Err("拒绝请求".into());
    }
    voice_shortcut::set_task_binding(&spec)
}

#[tauri::command]
fn set_voice_shortcut_suspended(window: WebviewWindow, suspended: bool) -> Result<(), String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    voice_shortcut::set_suspended(suspended);
    Ok(())
}

fn show(app: &AppHandle, label: &str) {
    if is_shutting_down() {
        return;
    }
    app.state::<island::FocusTracker>().observe_foreground();
    if let Some(window) = app.get_webview_window(label) {
        log_bridge_note("INFO", "win_show", Some(label), None, None);
        if label == "main" {
            island::show_main_window(&window);
            return;
        }
        if label == "island" {
            island::set_no_activate(&window, false);
        }
        let _ = window.unminimize();
        let _ = window.show();
        island::wake_webview(&window);
        let _ = window.set_focus();
    }
}

/// Brings the main StarDive window back above the browser once OAuth sign-in succeeds.
fn bring_main_to_front_after_login(app: &AppHandle) {
    if is_shutting_down() {
        return;
    }
    let app_ui = app.clone();
    let _ = app.run_on_main_thread(move || {
        if is_shutting_down() {
            return;
        }
        if let Some(window) = app_ui.get_webview_window("main") {
            log_bridge_note("INFO", "win_show", Some("main_login"), None, None);
            island::show_main_window(&window);
            // Briefly pulse topmost so Windows foreground lock cannot leave the app behind the browser.
            let _ = window.set_always_on_top(true);
            let _ = window.set_focus();
            let _ = window.set_always_on_top(false);
        }
    });
}

static BRIDGE_LOG_LOCK: Mutex<()> = Mutex::new(());

fn service_home_dir() -> Option<PathBuf> {
    brain_manager::default_service_home_dir()
}

const CREATE_NO_WINDOW: u32 = 0x0800_0000;

fn spawn_breakaway(cmd: &mut Command, base_flags: u32) -> std::io::Result<Child> {
    spawn_breakaway_with(base_flags, |flags| cmd.creation_flags(flags).spawn())
}

fn system32_exe(name: &str) -> PathBuf {
    PathBuf::from(std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into()))
        .join("System32")
        .join(name)
}

fn sanitize_log_token(raw: &str) -> String {
    let cleaned: String = raw
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.'))
        .take(40)
        .collect();
    if cleaned.is_empty() { "unknown".into() } else { cleaned }
}

fn append_bridge_log_line(line: &str) {
    let Some(home) = service_home_dir() else { return };
    let _guard = BRIDGE_LOG_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let dir = home.join(".stardive").join("logs");
    if std::fs::create_dir_all(&dir).is_err() {
        return;
    }
    let log = dir.join("desktop-bridge.log");
    if let Ok(meta) = std::fs::metadata(&log)
        && meta.len() > 262_144
    {
        let backup = dir.join("desktop-bridge.1.log");
        let _ = std::fs::remove_file(&backup);
        let _ = std::fs::rename(&log, &backup);
    }
    if let Ok(mut file) = std::fs::OpenOptions::new().create(true).append(true).open(&log) {
        let _ = writeln!(file, "{line}");
    }
}

pub(crate) fn log_bridge_note(level: &str, stage: &str, op: Option<&str>, os_err: Option<i32>, code: Option<i64>) {
    let mut parts = vec![format!("{level} stardive {}", sanitize_log_token(stage))];
    if let Some(op) = op {
        parts.push(format!("op={}", sanitize_log_token(op)));
    }
    if let Some(err) = os_err {
        parts.push(format!("os_err={err}"));
    }
    if let Some(c) = code {
        parts.push(format!("code={c}"));
    }
    append_bridge_log_line(&parts.join(" "));
}

pub(crate) fn log_bridge_error(stage: &str, op: Option<&str>, os_err: Option<i32>, exit_code: Option<i32>) {
    log_bridge_note("ERROR", stage, op, os_err, exit_code.map(i64::from));
}

fn notify(app: &AppHandle, msg: Value) {
    app.state::<BridgeControlWriter>().push_control(app, msg.to_string());
}

fn notify_stop(app: &AppHandle) {
    let payload = json!({"stop": true}).to_string();
    let running = app.state::<Running>();
    let deadline = std::time::Instant::now() + Duration::from_millis(150);
    loop {
        match running.0.try_lock() {
            Ok(mut lock) => {
                if let Some(pipe) = lock.as_mut()
                    && let Err(err) = writeln!(pipe, "{payload}").and_then(|()| pipe.flush())
                {
                    log_bridge_note("WARNING", "stop_pipe_write", None, err.raw_os_error(), None);
                }
                return;
            }
            Err(std::sync::TryLockError::Poisoned(e)) => {
                let mut lock = e.into_inner();
                if let Some(pipe) = lock.as_mut() {
                    let _ = writeln!(pipe, "{payload}").and_then(|()| pipe.flush());
                }
                return;
            }
            Err(std::sync::TryLockError::WouldBlock) => {
                if std::time::Instant::now() >= deadline {
                    // The control writer is blocked on a full 4 KB pipe to a hung child.
                    // Terminate the child so the pipe breaks immediately without freezing the UI thread.
                    log_bridge_note("WARNING", "stop_pipe_stalled_kill", None, None, None);
                    app.state::<ActiveChild>().terminate_if_running();
                    return;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
        }
    }
}

static SHUTTING_DOWN: AtomicBool = AtomicBool::new(false);
static SILENT_QUIT: AtomicBool = AtomicBool::new(false);

fn stop(app: &AppHandle) {
    let active = app.state::<session_host::SessionHost>().stop_active();
    let has_running = app.state::<Running>().may_have_child();
    let (run_cancel_local, run_notify_stop) = stop_dispatch_plan(active, has_running);
    if run_cancel_local {
        cancel_local(app, None);
    }
    if run_notify_stop {
        let bg = app.clone();
        let _ = std::thread::Builder::new()
            .name("stardive-stop".into())
            .spawn(move || notify_stop(&bg));
    }
}

fn cancel_local(app: &AppHandle, reason: Option<&str>) {
    let gate = app.state::<NativeMicGate>();
    let mut stream = gate.stream.lock().unwrap_or_else(|e| e.into_inner());
    gate.open.store(false, Ordering::Release);
    *stream = None;
    app.state::<native_audio::NativeAudioService>().interrupt();
    drop(stream);
    if !is_silent_quit() {
        let _ = app.emit_to("island", "confirm_dismiss", json!({}));
        let _ = app.emit_to("island", "ui_surface_escape", json!({}));
        let _ = app.emit_to("pinned", "ui_surface_escape", json!({}));
        let _ = app.emit("cancel", reason);
    }
    clear_overlay(app);
}

/// Ordered, idempotent desktop exit sequence (runs synchronously on a worker
/// thread or during process exit):
/// 1. Cancel any in-flight 30 s resident Brain startup wait lock-free;
/// 2. Gate mic, stop active session, stop native audio,
///    and synchronously break any stalled 4 KB bridge pipe via `notify_stop`;
/// 3. Join the settings control writer thread;
/// 4. Join the Rust `SessionHost` worker thread;
/// 5. Stop the resident Python Brain cleanly.
fn shutdown_app_services(app: &AppHandle) {
    let silent = is_silent_quit();
    app.state::<brain_manager::BrainManager>().request_shutdown();
    session_lock::shutdown();
    voice_shortcut::shutdown();
    island::shutdown();
    {
        let gate = app.state::<NativeMicGate>();
        let mut stream = gate.stream.lock().unwrap_or_else(|e| e.into_inner());
        gate.open.store(false, Ordering::Release);
        *stream = None;
    }
    app.state::<session_host::SessionHost>().stop_active();
    if !silent {
        let _ = app.emit_to("island", "confirm_dismiss", json!({}));
        let _ = app.emit("cancel", ());
    }
    clear_overlay(app);
    app.state::<native_audio::NativeAudioService>().stop(None);
    notify_stop(app);
    app.state::<BridgeControlWriter>().shutdown();
    app.state::<session_host::SessionHost>().shutdown();
    app.state::<brain_manager::BrainManager>().shutdown();
}

pub(crate) fn is_shutting_down() -> bool {
    SHUTTING_DOWN.load(Ordering::Acquire)
}

pub(crate) fn is_silent_quit() -> bool {
    SILENT_QUIT.load(Ordering::Acquire)
}

fn begin_quit_inner(app: &AppHandle, silent: bool) {
    if silent {
        SILENT_QUIT.store(true, Ordering::Release);
    }
    if SHUTTING_DOWN.swap(true, Ordering::AcqRel) {
        return;
    }
    // Immediately abort any 30 s resident Brain startup wait and gate UI/audio
    // before handing blocking joins off the main UI thread.
    app.state::<brain_manager::BrainManager>().request_shutdown();
    {
        let gate = app.state::<NativeMicGate>();
        let mut stream = gate.stream.lock().unwrap_or_else(|e| e.into_inner());
        gate.open.store(false, Ordering::Release);
        *stream = None;
    }
    app.state::<native_audio::NativeAudioService>().interrupt();
    if let Ok(mut guard) = app.state::<UpdatePromptStore>().0.lock() {
        guard.payload = None;
    }
    let app_ui = app.clone();
    let _ = app.run_on_main_thread(move || {
        answer::clear_and_hide(&app_ui);
        if let Some(update_win) = app_ui.get_webview_window("update") {
            let _ = update_win.destroy();
        }
        for label in ["island", "pinned"] {
            if let Some(win) = app_ui.get_webview_window(label) {
                island::hide_no_activate(&win);
            }
        }
        if let Some(main_win) = app_ui.get_webview_window("main") {
            island::hide_main_window(&main_win);
        }
    });
    app.state::<session_host::SessionHost>().stop_active();
    if !silent {
        let _ = app.emit_to("island", "confirm_dismiss", json!({}));
        let _ = app.emit("cancel", ());
    }
    clear_overlay(app);
    let bg = app.clone();
    let _ = std::thread::Builder::new().name("stardive-quit".into()).spawn(move || {
        // Hard failsafe: never leave a zombie unresponsive window if a Win32/OS call stalls.
        let _ = std::thread::Builder::new()
            .name("stardive-quit-watchdog".into())
            .spawn(|| {
                std::thread::sleep(Duration::from_millis(3500));
                std::process::exit(0);
            });
        shutdown_app_services(&bg);
        bg.exit(0);
    });
}

fn begin_quit(app: &AppHandle) {
    begin_quit_inner(app, false);
}

/// Immediate, silent self-quit triggered by a verified `app.quit` brain event (`R-QUIT-01`).
/// Clears and hides the Corner Answer / floating windows without emitting `"cancel"` toasts.
pub(crate) fn begin_silent_quit(app: &AppHandle) {
    begin_quit_inner(app, true);
}

fn panel_inner(app: AppHandle, action: &str) -> Result<(), String> {
    match action {
        "stop" => stop(&app),
        "stop-task-only" => {
            let _ = app.state::<session_host::SessionHost>().stop_task_only();
            let _ = app.emit_to("island", "task-stop", ());
        }
        "cancel-login" => notify(&app, json!({"cancel_login":true})),
        "settings" => {
            show(&app, "main");
            let _ = app.emit_to("main", "open-settings", ());
        }
        "general-settings" | "privacy-settings" | "account-settings" | "login-account" | "refresh-account" => {
            show(&app, "main");
            let _ = app.emit_to("main", action, ());
        }
        "guide" => {
            show(&app, "main");
            let _ = app.emit_to("main", "open-guide", ());
        }
        "copy-diagnostic" => {
            let _ = app.emit_to("main", "copy-diagnostic", ());
        }
        "feedback" => {
            show(&app, "main");
            let _ = app.emit_to("main", "feedback", ());
        }
        "voice-settings" => {
            show(&app, "main");
            let _ = app.emit_to("main", "voice-settings", ());
        }
        "history" => {
            show(&app, "main");
            let _ = app.emit_to("main", "open-history", ());
        }
        "check-update" => {
            show(&app, "main");
            let _ = app.emit_to("main", "open-update", ());
        }
        "setup-complete" => {
            if is_shutting_down() {
                return Ok(());
            }
            let island = app.get_webview_window("island").ok_or("找不到小岛")?;
            island::show_no_activate(&island)?;
            app.emit_to("island", "setup-complete", ()).map_err(|e| e.to_string())?;
        }
        "wake-island" => {
            wake_island_no_activate(&app, true);
        }
        "invoke-island" => {
            wake_island_no_activate(&app, true);
            let _ = app.emit_to("island", "island-invoke", ());
        }
        "hide-island" => {
            hide_island_window(&app, false);
        }
        "reset-island-position" => {
            reset_island_position(&app);
        }
        "tray-toggle-voice" => {
            wake_island_no_activate(&app, true);
            let _ = app.emit_to("island", "voice-toggle", ());
        }
        "input" => {
            // Wake without stealing focus; app.js openInput() calls island_focus(true)
            // only if typing is actually permitted (no active approval/recording/working).
            wake_island_no_activate(&app, true);
            let _ = app.emit_to("island", "input", ());
        }
        "hide" => {
            voice_shortcut::set_suspended(false);
            let _ = app.emit_to("main", "cancel-recording", ());
            if let Some(main_win) = app.get_webview_window("main") {
                island::hide_main_window(&main_win);
            }
            app.state::<island::FocusTracker>().restore_external_focus(None);
        }
        "dismiss-latest" => app.state::<session_host::SessionHost>().dismiss_ink(true),
        "clear" | "dismiss-ink" | "fade" => {
            if action != "fade" {
                clear_overlay(&app);
            }
            if action == "dismiss-ink" {
                let _ = app.emit_to("island", "answer_escape", ());
                app.state::<session_host::SessionHost>().dismiss_ink(false);
                notify(&app, json!({"action":"clear"}));
            }
        }
        "reset-brain" => {
            app.state::<session_host::SessionHost>().disconnect();
            let app_bg = app.clone();
            std::thread::spawn(move || {
                app_bg
                    .state::<brain_manager::BrainManager>()
                    .stop_resident_if_external_control();
            });
        }
        "quit" => {
            begin_quit(&app);
        }
        _ => return Err("未知命令".into()),
    }
    Ok(())
}

#[tauri::command]
fn panel(app: AppHandle, window: WebviewWindow, action: &str) -> Result<(), String> {
    if !matches!(window.label(), "main" | "island") {
        return Err("拒绝请求".into());
    }
    panel_inner(app, action)
}

#[tauri::command]
fn confirm_reply(app: AppHandle, window: WebviewWindow, confirm_id: String, approved: bool) -> Result<(), String> {
    // Dialogue Consent (macOS parity): the WebView has no click-approval path;
    // any attempt to send `approved == true` fails closed immediately as a decline.
    if window.label() != "island" || confirm_id.is_empty() || confirm_id.len() > 128 {
        return Err("拒绝请求".into());
    }
    if approved {
        let _ = app
            .state::<session_host::SessionHost>()
            .reply_confirm(confirm_id, false);
        return Err("拒绝请求".into());
    }
    app.state::<session_host::SessionHost>()
        .reply_confirm(confirm_id, false)
}

#[tauri::command]
fn confirm_text_reply(
    app: AppHandle,
    window: WebviewWindow,
    confirm_id: String,
    text: String,
) -> Result<String, String> {
    // Dialogue Consent (macOS parity): typed confirmation text is validated in Rust against
    // the active pending confirmation card and post-visibility settle window (no raw bool approve).
    let trimmed = text.trim();
    if window.label() != "island"
        || confirm_id.is_empty()
        || confirm_id.len() > 128
        || trimmed.is_empty()
        || trimmed.chars().count() > 200
    {
        return Err("拒绝请求".into());
    }
    app.state::<session_host::SessionHost>()
        .reply_confirm_text(confirm_id, trimmed.to_owned())
}

#[tauri::command]
fn ui_action(
    app: AppHandle,
    window: WebviewWindow,
    surface_id: String,
    action: String,
    epoch: Option<u64>,
    context: Option<serde_json::Map<String, Value>>,
) -> Result<(), String> {
    if !matches!(window.label(), "island" | "pinned")
        || surface_id.is_empty()
        || surface_id.len() > 64
        || action.is_empty()
        || action.len() > 64
    {
        return Err("拒绝请求".into());
    }
    app.state::<session_host::SessionHost>().send_ui_action(
        app.clone(),
        freefall_client_core::protocol::UiAction {
            surface_id,
            action,
            epoch,
            context,
        },
    )
}

#[tauri::command]
fn answer_insert(app: AppHandle, window: WebviewWindow, text: String) -> Result<(), String> {
    if !matches!(window.label(), "island" | "pinned") || text.trim().is_empty() || text.chars().count() > 2000 {
        return Err("拒绝请求".into());
    }
    app.state::<session_host::SessionHost>()
        .send_answer_insert(app.clone(), text)
}

#[tauri::command]
fn island_resize(window: WebviewWindow, height: u32) -> Result<(), String> {
    if window.label() != "island" {
        return Err("拒绝请求".into());
    }
    let clamped = height.clamp(82, 520) as f64;
    let scale = window.scale_factor().unwrap_or(1.0);
    let _ = island::set_size_no_activate(
        &window,
        (540.0 * scale).round() as i32,
        (clamped * scale).round() as i32,
    );
    if !island::is_dragging()
        && let Some(m) = window
            .current_monitor()
            .ok()
            .flatten()
            .or_else(|| window.primary_monitor().ok().flatten())
        && let Ok(size) = window.outer_size()
    {
        let (w, h) = (size.width as i32, size.height as i32);
        let key = monitor_key(&m);
        let saved = window
            .app_handle()
            .state::<IslandPositions>()
            .0
            .lock()
            .ok()
            .and_then(|map| map.get(&key).copied());
        let (tx, ty) = island_frame_for_offset(monitor_work_area(&m), m.scale_factor(), w, h, saved);
        if window.outer_position().is_ok_and(|p| p.x != tx || p.y != ty) {
            PROGRAMMATIC_ISLAND_MOVE.store(true, Ordering::Release);
            let _ = island::set_pos_no_activate(&window, tx, ty);
            PROGRAMMATIC_ISLAND_MOVE.store(false, Ordering::Release);
        }
    }
    if height <= 140 {
        let _ = answer::position(window.app_handle());
    }
    Ok(())
}

#[tauri::command]
fn pinned_layout(window: WebviewWindow, visible: bool, height: u32) -> Result<(), String> {
    if window.label() != "pinned" {
        return Err("拒绝请求".into());
    }
    let app = window.app_handle();
    if !visible {
        if let Ok(mut slot) = app.state::<PinnedDragPos>().0.lock() {
            *slot = None;
        }
        freefall_windows::win::monitor::set_pinned_window(0);
        let _ = island::set_click_through(&window, true);
        island::hide_no_activate(&window);
        return Ok(());
    }
    if is_shutting_down() {
        return Ok(());
    }
    let was_visible = island::is_hwnd_visible(&window);
    let clamped = height.clamp(68, 420) as f64;
    if let Ok(raw) = window.hwnd() {
        freefall_windows::win::monitor::set_pinned_window(raw.0 as isize);
    }
    if !was_visible {
        let monitor = app
            .get_webview_window("island")
            .and_then(|i| monitor_at_cursor(&i))
            .or_else(|| window.primary_monitor().ok().flatten());
        if let Some(m) = monitor {
            let area = m.work_area();
            let scale = m.scale_factor();
            let bounds = [
                area.position.x,
                area.position.y,
                area.size.width as i32,
                area.size.height as i32,
            ];
            let width_px = (304.0 * scale).round() as i32;
            let height_px = (clamped * scale).round() as i32;
            let margin_x = (16.0 * scale).round() as i32;
            let margin_y = (14.0 * scale).round() as i32;
            let (mut px, mut py) = app
                .state::<PinnedDragPos>()
                .0
                .lock()
                .ok()
                .and_then(|slot| *slot)
                .unwrap_or_else(|| {
                    (
                        (area.position.x + area.size.width as i32 - width_px - margin_x).max(area.position.x),
                        area.position.y + margin_y,
                    )
                });
            if let Some(ans) = app.get_webview_window("answer")
                && island::is_hwnd_visible(&ans)
                && let Ok(apos) = ans.outer_position()
                && let Ok(asize) = ans.outer_size()
                && let Some([wx, wy]) = answer::avoid_answer(
                    [px, py, width_px, height_px],
                    [apos.x, apos.y, asize.width as i32, asize.height as i32],
                    bounds,
                    scale,
                )
            {
                px = wx;
                py = wy;
            }
            set_pinned_bounds_programmatic(&window, px, py, width_px, height_px);
        } else {
            let scale = window.scale_factor().unwrap_or(1.0);
            let _ = island::set_size_no_activate(
                &window,
                (304.0 * scale).round() as i32,
                (clamped * scale).round() as i32,
            );
        }
        let _ = island::set_click_through(&window, false);
        let _ = island::show_no_activate(&window);
    } else {
        let scale = window.scale_factor().unwrap_or(1.0);
        let _ = island::set_size_no_activate(
            &window,
            (304.0 * scale).round() as i32,
            (clamped * scale).round() as i32,
        );
    }
    let _ = answer::position(app);
    Ok(())
}

fn open_bridge_stderr(home: &std::path::Path) -> Stdio {
    let _guard = BRIDGE_LOG_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let dir = home.join(".stardive").join("logs");
    if std::fs::create_dir_all(&dir).is_err() {
        return Stdio::null();
    }
    let log = dir.join("desktop-bridge.log");
    if let Ok(meta) = std::fs::metadata(&log)
        && meta.len() > 262_144
    {
        let backup = dir.join("desktop-bridge.1.log");
        let _ = std::fs::remove_file(&backup);
        let _ = std::fs::rename(&log, &backup);
    }
    match std::fs::OpenOptions::new().create(true).append(true).open(&log) {
        Ok(file) => Stdio::from(file),
        Err(_) => Stdio::null(),
    }
}

pub(crate) fn launch(root: &std::path::Path, use_boot: bool) -> Result<Command, String> {
    let home = service_home_dir().ok_or("无法确定本机用户目录")?;
    std::fs::create_dir_all(&home).map_err(|_| "无法打开账号目录")?;
    let mut cmd = Command::new(root.join("brain/python/python.exe"));
    for (key, _) in std::env::vars_os() {
        let name = key.to_string_lossy().to_ascii_uppercase();
        if ["STARDIVE_", "FREEFALL_", "SEEDDIVE_", "RAIXIS_", "PYTHON"]
            .iter()
            .any(|s| name.starts_with(s))
            || name.ends_with("_BASE_URL")
            || name.ends_with("_API_KEY")
            || name == "BROWSER"
        {
            cmd.env_remove(key);
        }
    }
    if official_build() {
        cmd.env("STARDIVE_EDITION", "official");
    }
    let mut args = vec!["-I", "-B", "-X", "utf8", "-u"];
    if use_boot && root.join("brain/boot.py").is_file() {
        args.push("brain/boot.py");
    }
    args.push("bridge.py");
    cmd.current_dir(root)
        .args(args)
        .env("STARDIVE_DESKTOP_UI", "1")
        .env("HOME", &home)
        .env("USERPROFILE", &home)
        .creation_flags(0x08000000)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(open_bridge_stderr(&home));
    if let Some(profile) = std::env::var_os("USERPROFILE") {
        cmd.env(
            "STARDIVE_BLURT_ASR",
            PathBuf::from(profile).join(".blurt/models/qwen3-asr-0.6b-int8"),
        );
    }
    Ok(cmd)
}

fn execute(app: AppHandle, mut req: Value, reservation: Option<&session_host::Reservation>) -> Result<Value, String> {
    if let Some(fields) = req.as_object_mut() {
        fields.remove("_previous");
    }
    let operation = req["op"].clone();
    let op = operation.as_str().ok_or("缺少操作")?;
    if op == "screens" {
        return desktop_enum::screens_json();
    }
    if op == "apps" {
        return desktop_enum::apps_json();
    }
    if !official_build()
        && matches!(
            op,
            "login" | "logout" | "whoami" | "recharge" | "funnel" | "feedback_submit"
        )
    {
        return Err("开源自编译版仅支持自有密钥或本地模型，不提供锐识账号服务。".into());
    }
    if op == "voice" {
        if app.state::<Running>().0.lock().is_ok_and(|l| l.is_some()) {
            return Err("请先停止当前任务".into());
        }
        let host = app.state::<session_host::SessionHost>();
        if req["speech"] == "raixis" {
            if !official_build() {
                return Err("开源自编译版不提供锐识云端语音，请使用本机转写或本机 Whisper。".into());
            }
            let val = execute(app.clone(), json!({"op": "whoami"}), None)?;
            let profile = session_host::RaixisProfile::from_bridge_value(&val);
            host.update_raixis_profile(Some(profile));
        }
        return host.run(reservation.ok_or("会话不可用")?, app.clone(), req);
    }
    if op == "task" {
        if app.state::<Running>().0.lock().is_ok_and(|l| l.is_some()) {
            return Err("请先停止当前任务".into());
        }
        if official_build()
            && req["provider"].as_str().unwrap_or("raixis") == "raixis"
            && app
                .state::<session_host::SessionHost>()
                .cached_raixis_profile()
                .is_none_or(|p| p.needs_refresh(session_host::RAIXIS_PROFILE_TTL))
            && let Ok(val) = execute(app.clone(), json!({"op": "whoami"}), None)
        {
            app.state::<session_host::SessionHost>()
                .update_raixis_profile(Some(session_host::RaixisProfile::from_bridge_value(&val)));
        }
        // Re-check after `whoami` to close the TOCTOU window with a concurrent settings operation.
        if app.state::<Running>().0.lock().is_ok_and(|l| l.is_some()) {
            return Err("请先停止当前任务".into());
        }
        let res = app
            .state::<session_host::SessionHost>()
            .run(reservation.ok_or("会话不可用")?, app.clone(), req);
        if res.as_ref().is_err_and(|e| session_host::is_auth_or_billing_error(e)) {
            app.state::<session_host::SessionHost>().invalidate_raixis_profile();
        }
        return res;
    }
    if op == "live" {
        if !official_build() {
            return Err("开源自编译版不提供锐识连续语音，请使用本机单次语音或打字。".into());
        }
        if app.state::<Running>().0.lock().is_ok_and(|l| l.is_some()) {
            return Err("请先停止当前任务".into());
        }
        if req["provider"].as_str().unwrap_or("raixis") == "raixis"
            && app
                .state::<session_host::SessionHost>()
                .cached_raixis_profile()
                .is_none_or(|p| p.needs_refresh(session_host::RAIXIS_PROFILE_TTL))
        {
            let val = execute(app.clone(), json!({"op": "whoami"}), None)?;
            app.state::<session_host::SessionHost>()
                .update_raixis_profile(Some(session_host::RaixisProfile::from_bridge_value(&val)));
        }
        // Re-check after `whoami` to close the TOCTOU window with a concurrent settings operation.
        if app.state::<Running>().0.lock().is_ok_and(|l| l.is_some()) {
            return Err("请先停止当前任务".into());
        }
        let res = app
            .state::<session_host::SessionHost>()
            .run(reservation.ok_or("会话不可用")?, app.clone(), req);
        if res.as_ref().is_err_and(|e| session_host::is_auth_or_billing_error(e)) {
            app.state::<session_host::SessionHost>().invalidate_raixis_profile();
        }
        return res;
    }
    let key_op = key_operation(op);
    let _download = if op == "asr_model" && req["action"] == "install" {
        Some(ASR_INSTALL.try_lock().map_err(|_| "已有模型正在下载")?)
    } else {
        None
    };
    let _update_dl = if op == "update_download" {
        Some(UPDATE_DOWNLOAD.try_lock().map_err(|_| "已有更新安装包正在下载")?)
    } else {
        None
    };
    if !matches!(
        op,
        "screens"
            | "apps"
            | "memory"
            | "notes"
            | "speaker"
            | "login"
            | "logout"
            | "whoami"
            | "recharge"
            | "voice_profile"
            | "mic_profile"
            | "asr_model"
            | "version_info"
            | "update_check"
            | "update_apply"
            | "update_download"
            | "history"
            | "diagnostic_report"
            | "feedback_qr"
            | "feedback_submit"
            | "funnel"
    ) && (!key_op || official_build())
    {
        return Err("未知操作".into());
    }
    if !official_build()
        && key_op
        && let Some((provider, "verify")) = op.split_once('_')
        && let Some(raw_url) = req["baseUrl"].as_str().map(str::trim).filter(|s| !s.is_empty())
    {
        let home = service_home_dir().ok_or("无法定位本机服务目录")?;
        endpoint_integrity::verify_runtime_base_url(&home, provider, raw_url)?;
    }
    // Safe runtime operations (memory, notes, speaker, voice/mic profile, whoami, diagnostics,
    // history, feedback, catalog checks) do not restart the resident Brain or touch desktop input,
    // so they never occupy the exclusive `Running` slot and remain available during an open Live session.
    // Only destructive Brain-restarting mutations (`login`, `logout`, `update_apply`, `<provider>_save/remove`)
    // claim the exclusive `Running` slot and are blocked while a task is actively executing.
    let read_memory = op == "memory" && req["action"] == "read";
    let runtime = app.state::<Running>();
    let exe = std::env::current_exe().map_err(|_| "无法定位客户端")?;
    let use_boot = !matches!(
        op,
        "version_info" | "update_check" | "update_apply" | "update_download" | "feedback_qr" | "feedback_submit"
    );
    let mut cmd = launch(exe.parent().ok_or("无法定位本机服务")?, use_boot)?;
    let mut lock = runtime.0.lock().map_err(|_| "任务状态异常")?;
    let host = app.state::<session_host::SessionHost>();
    let task_exec = host.is_task_executing();
    let exclusive_job = check_bridge_op_allowed(op, lock.is_some(), task_exec).map_err(str::to_string)?;
    if exclusive_job && host.is_busy() {
        app.state::<NativeMicGate>().open.store(false, Ordering::Release);
        host.pause_live_audio_for_exclusive_op();
        if host.is_task_executing() {
            return Err("请先停止当前任务".into());
        }
    }
    let mut child = cmd.spawn().map_err(|err| {
        log_bridge_error("bridge_spawn", Some(op), err.raw_os_error(), None);
        "找不到内置 Python 服务".to_string()
    })?;
    let job_state = app.state::<ChildJobState>();
    if let Some(job_obj) = job_state.0.as_ref()
        && let Err(hr) = job_obj.assign(&child)
    {
        log_bridge_note("WARNING", "job_assign_failed", Some(op), Some(hr), None);
    }
    let mut pipe = child.stdin.take().ok_or_else(|| {
        let _ = child.kill();
        let _ = child.wait();
        log_bridge_error("bridge_stdin_missing", Some(op), None, None);
        "无法提交指令".to_string()
    })?;
    if let Err(err) = writeln!(pipe, "{req}").and_then(|()| pipe.flush()) {
        log_bridge_error("bridge_stdin_write", Some(op), err.raw_os_error(), None);
        drop(pipe);
        let _ = child.kill();
        let _ = child.wait();
        return Err("无法提交指令".into());
    }
    let active_child = app.state::<ActiveChild>();
    let control_writer = app.state::<BridgeControlWriter>();
    let child_pid = child.id();
    let _running_guard = if exclusive_job {
        *lock = Some(pipe);
        active_child.set(child_pid);
        control_writer.activate_session(&app);
        RunningSlotGuard {
            runtime: &runtime,
            active_child: &active_child,
            control_writer: &control_writer,
            pid: Some(child_pid),
            held_stdin: None,
        }
    } else {
        // Hold stdin open until child.wait() finishes so bridge watch_shutdown() never sees early EOF.
        RunningSlotGuard {
            runtime: &runtime,
            active_child: &active_child,
            control_writer: &control_writer,
            pid: None,
            held_stdin: Some(pipe),
        }
    };
    drop(lock);
    let mut result = Err("操作已停止或本机服务意外退出".to_string());
    if let Some(stdout) = child.stdout.take() {
        let mut reader = BufReader::new(stdout);
        let mut raw_line = Vec::new();
        loop {
            raw_line.clear();
            match reader.read_until(b'\n', &mut raw_line) {
                Ok(0) => break,
                Ok(_) => {
                    let line = String::from_utf8_lossy(&raw_line);
                    let trimmed = line.trim_end_matches(&['\r', '\n'][..]);
                    let Ok(msg) = serde_json::from_str::<Value>(trimmed) else {
                        continue;
                    };
                    match msg["event"].as_str() {
                        Some("voice_model_progress") if op == "voice_profile" => {
                            let _ = app.emit_to("main", "voice-model-progress", &msg);
                        }
                        Some("asr_progress") if op == "asr_model" => {
                            let _ = app.emit_to("main", "asr-progress", &msg);
                        }
                        Some("update_progress") if op == "update_download" => {
                            let _ = app.emit_to("main", "update-progress", &msg);
                        }
                        Some("draw") => {
                            let ev = &msg["drawing"];
                            let ok = native_draw::RawDrawEvent::from_desktop(ev).is_ok_and(|raw| {
                                app.try_state::<native_overlay::NativeOverlayService>()
                                    .is_some_and(|overlay| overlay.draw(raw))
                            });
                            notify(&app, json!({"draw": ev["id"], "ok": ok}));
                        }
                        Some("result") => result = Ok(msg["value"].clone()),
                        Some("failure") => result = Err(msg["text"].as_str().unwrap_or("操作失败").to_string()),
                        Some("status" | "answer" | "step") => {
                            let _ = app.emit("progress", msg);
                        }
                        _ => {}
                    }
                }
                Err(err) => {
                    log_bridge_error("bridge_stdout_read", Some(op), err.raw_os_error(), None);
                    break;
                }
            }
        }
    }
    let status = child.wait().ok().and_then(|s| s.code());
    // Clear the tracked child PID immediately after wait() reaps it so a recycled
    // OS PID can never be targeted while writing logs or journal rows below.
    if exclusive_job {
        active_child.clear_if(child_pid);
    }
    if status != Some(0) || result.is_err() {
        log_bridge_note("WARNING", "bridge_exit", Some(op), None, status.map(i64::from));
    }
    drop(_running_guard);
    if op == "recharge" && result.is_ok() {
        app.state::<session_host::SessionHost>().invalidate_raixis_profile();
    }
    if op == "memory"
        && !read_memory
        && let Ok(ref snapshot) = result
    {
        let provider = req["provider"].as_str().unwrap_or("raixis");
        let (text, enabled) = session_host::LocalMemory::format_from_snapshot(snapshot);
        app.state::<session_host::SessionHost>()
            .sync_memory(provider, text, enabled, req["action"] == "clear");
    }
    if matches!(op, "whoami" | "login")
        && let Ok(ref val) = result
    {
        app.state::<session_host::SessionHost>()
            .update_raixis_profile(Some(session_host::RaixisProfile::from_bridge_value(val)));
        if op == "login" {
            app.state::<session_host::SessionHost>().disconnect();
            app.state::<brain_manager::BrainManager>().stop_resident();
            bring_main_to_front_after_login(&app);
        }
    }
    if op == "logout" && result.is_ok() {
        app.state::<session_host::SessionHost>().update_raixis_profile(None);
        app.state::<session_host::SessionHost>().disconnect();
        app.state::<brain_manager::BrainManager>().stop_resident();
    }
    if is_key_mutation_op(op) && result.is_ok() {
        app.state::<session_host::SessionHost>().disconnect();
        app.state::<brain_manager::BrainManager>().stop_resident();
    }
    if op == "update_apply" && result.is_ok() {
        app.state::<session_host::SessionHost>().disconnect();
        let _ = app.state::<brain_manager::BrainManager>().restart_for_hotfix();
    }
    result
}

#[tauri::command]
fn journal_enabled() -> bool {
    journal::ROOT.is_some()
}

#[tauri::command]
async fn live_pcm(app: AppHandle, window: WebviewWindow, stream: String, pcm: String) -> Result<(), String> {
    if window.label() != "island" || stream.len() != 36 {
        return Err("实时音频格式不符".into());
    }
    let raw = decode_base64_pcm(&pcm).ok_or("实时音频格式不符")?;
    app.state::<session_host::SessionHost>()
        .push_live_pcm20ms(&stream, &raw);
    Ok(())
}

fn decode_base64_pcm(input: &str) -> Option<Vec<u8>> {
    // A single 960-byte frame encodes without padding.
    if input.len() != freefall_windows::audio::LIVE_PACKET_BYTES / 3 * 4 || input.contains('=') {
        return None;
    }
    decode_pcm(input)
}

fn decode_pcm(input: &str) -> Option<Vec<u8>> {
    if input.len() > 1_920_000 || input.trim_end_matches('=').contains('=') || input.ends_with("===") {
        return None;
    }
    let val = |b: u8| -> Option<u32> {
        match b {
            b'A'..=b'Z' => Some((b - b'A') as u32),
            b'a'..=b'z' => Some((b - b'a' + 26) as u32),
            b'0'..=b'9' => Some((b - b'0' + 52) as u32),
            b'+' => Some(62),
            b'/' => Some(63),
            _ => None,
        }
    };
    let bytes = input.as_bytes();
    if !bytes.len().is_multiple_of(4) {
        return None;
    }
    let mut out = Vec::with_capacity(bytes.len() / 4 * 3);
    for quad in bytes.as_chunks::<4>().0 {
        let a = val(quad[0])?;
        let b = val(quad[1])?;
        out.push(((a << 2) | (b >> 4)) as u8);
        if quad[2] != b'=' {
            let c = val(quad[2])?;
            out.push((((b & 0x0F) << 4) | (c >> 2)) as u8);
            if quad[3] != b'=' {
                let d = val(quad[3])?;
                out.push((((c & 0x03) << 6) | d) as u8);
            }
        }
    }
    Some(out)
}

#[tauri::command]
async fn live_audio(
    app: AppHandle,
    window: WebviewWindow,
    stream: String,
    active: bool,
    by_idle_silence: Option<bool>,
    idle: Option<bool>,
) -> Result<(), String> {
    if window.label() != "island" || stream.len() != 36 {
        return Err("拒绝请求".into());
    }
    let exclusive_running = active && app.state::<Running>().0.lock().is_ok_and(|l| l.is_some());
    check_live_input_allowed(active, exclusive_running).map_err(str::to_string)?;
    let by_idle = by_idle_silence.or(idle).unwrap_or(false);
    tauri::async_runtime::spawn_blocking(move || {
        let host = app.state::<session_host::SessionHost>();
        host.set_live_audio(stream, active, by_idle)
    })
    .await
    .map_err(|_| "实时语音控制失败".to_string())?
}

#[tauri::command]
fn live_playback(app: AppHandle, window: WebviewWindow, stream: String, enabled: bool) -> Result<(), String> {
    if window.label() != "island" || stream.len() != 36 {
        return Err("拒绝请求".into());
    }
    app.state::<session_host::SessionHost>()
        .set_live_playback(&stream, enabled)
}

#[tauri::command]
async fn live_text(app: AppHandle, window: WebviewWindow, stream: String, text: String) -> Result<(), String> {
    if window.label() != "island" || !island::is_hwnd_visible(&window) {
        return Err("拒绝请求".into());
    }
    let payload = validate_live_text_payload(&stream, &text).map_err(str::to_string)?;
    let exclusive_running = app.state::<Running>().0.lock().is_ok_and(|l| l.is_some());
    check_live_input_allowed(true, exclusive_running).map_err(str::to_string)?;
    tauri::async_runtime::spawn_blocking(move || {
        let host = app.state::<session_host::SessionHost>();
        host.send_live_text(stream, payload)
    })
    .await
    .map_err(|_| "实时文本传输失败".to_string())?
}

#[tauri::command]
async fn native_mic_devices(
    app: AppHandle,
    window: WebviewWindow,
    device_id: Option<String>,
    device_label: Option<String>,
) -> Result<Vec<Value>, String> {
    if !matches!(window.label(), "main" | "island") {
        return Err("拒绝请求".into());
    }
    tauri::async_runtime::spawn_blocking(move || {
        let devices = app.state::<native_audio::NativeAudioService>().list_devices()?;
        let selected = if device_id.as_deref().is_some_and(|id| !id.is_empty()) {
            freefall_windows::audio::match_device(&devices, device_id.as_deref(), device_label.as_deref())
        } else {
            devices.iter().find(|d| d.is_default)
        };
        Ok(devices
            .iter()
            .map(|d| {
                json!({"id": d.id, "name": d.name, "isDefault": d.is_default,
                "selected": selected.is_some_and(|s| s.id == d.id)})
            })
            .collect())
    })
    .await
    .map_err(|_| "无法枚举原生麦克风".to_string())?
}

#[tauri::command]
async fn native_mic_start(
    app: AppHandle,
    window: WebviewWindow,
    stream: String,
    device_id: Option<String>,
    device_label: Option<String>,
    echo_cancel: Option<bool>,
) -> Result<Value, String> {
    if window.label() != "island" || stream.len() != 36 {
        return Err("拒绝请求".into());
    }
    let generation = {
        let gate = app.state::<NativeMicGate>();
        let mut current = gate.stream.lock().unwrap_or_else(|e| e.into_inner());
        gate.open.store(false, Ordering::Release);
        *current = Some(stream.clone());
        app.state::<native_audio::NativeAudioService>().generation()
    };
    tauri::async_runtime::spawn_blocking(move || {
        let gate_state = app.state::<NativeMicGate>();
        let gate_open = gate_state.open.clone();
        let app_pkt = app.clone();
        let app_status = app.clone();
        let last_emit = Arc::new(AtomicU64::new(0));
        let started_at = std::time::Instant::now();
        let cfg = native_audio::CaptureConfig {
            stream_id: stream.clone(),
            device_id,
            device_label,
            echo_cancel: echo_cancel.unwrap_or(true),
            process_loopback: None,
        };
        let on_pcm: native_audio::RawPcmCallback = Arc::new(move |sid, pcm, rms| {
            if !gate_open.load(Ordering::Acquire)
                || app_pkt
                    .state::<NativeMicGate>()
                    .stream
                    .lock()
                    .ok()
                    .and_then(|s| s.clone())
                    .as_deref()
                    != Some(sid)
            {
                return;
            }
            app_pkt
                .state::<session_host::SessionHost>()
                .push_live_pcm20ms(sid, &pcm);
            let elapsed_ms = started_at.elapsed().as_millis() as u64;
            let prev = last_emit.load(Ordering::Relaxed);
            if elapsed_ms.saturating_sub(prev) >= 85 {
                last_emit.store(elapsed_ms, Ordering::Relaxed);
                let _ = app_pkt.emit_to(
                    "island",
                    "native-mic",
                    json!({"stream": sid, "kind": "level", "rms": rms}),
                );
            }
        });
        let on_status: native_audio::StatusCallback = Arc::new(move |sid, kind, detail| {
            let _ = app_status.emit_to(
                "island",
                "native-mic",
                json!({"stream": sid, "kind": kind, "detail": detail}),
            );
        });
        match app
            .state::<native_audio::NativeAudioService>()
            .start_current(generation, cfg, on_pcm, Some(on_status))
        {
            Ok(info) => Ok(json!({
                "ok": true,
                "mode": info.mode,
                "deviceId": info.device_id,
                "device": info.device_name,
                "sampleRate": info.sample_rate,
                "lowLatency": info.low_latency,
                "loopback": info.loopback_mode,
            })),
            Err(err) => Ok(json!({
                "ok": false,
                "error": err,
            })),
        }
    })
    .await
    .map_err(|_| "原生麦克风启动失败".to_string())?
}

#[tauri::command]
fn native_mic_gate(app: AppHandle, window: WebviewWindow, stream: String, open: bool) {
    if window.label() != "island" || stream.len() != 36 || is_shutting_down() {
        return;
    }
    let gate = app.state::<NativeMicGate>();
    if let Ok(current) = gate.stream.lock()
        && current.as_deref() == Some(stream.as_str())
    {
        gate.open.store(open, Ordering::Release);
    }
}

#[tauri::command]
async fn native_mic_stop(app: AppHandle, window: WebviewWindow, stream: Option<String>) {
    if !matches!(window.label(), "island" | "main") {
        return;
    }
    let _ = tauri::async_runtime::spawn_blocking(move || {
        let gate = app.state::<NativeMicGate>();
        {
            let mut current = gate.stream.lock().unwrap_or_else(|e| e.into_inner());
            if stream.is_none() || *current == stream {
                gate.open.store(false, Ordering::Release);
                *current = None;
            }
        }
        app.state::<native_audio::NativeAudioService>().stop(stream.as_deref());
    })
    .await;
}

#[tauri::command]
fn launch_at_login(window: WebviewWindow, action: String, enabled: Option<bool>) -> Result<bool, String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    const RUN_KEY: &str = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run";
    const RUN_NAME: &str = "StarDive";
    const LEGACY_RUN_NAME: &str = "StarDiveIslandTest007";
    let exe = std::env::current_exe().map_err(|_| "无法定位客户端")?;
    let expected = format!("\"{}\"", exe.display());
    let exe_lower = exe.display().to_string().to_ascii_lowercase();
    let reg_exe = system32_exe("reg.exe");
    if action == "set" {
        let on = enabled.unwrap_or(false);
        let status = if on {
            let st = Command::new(&reg_exe)
                .args(["add", RUN_KEY, "/v", RUN_NAME, "/t", "REG_SZ", "/d", &expected, "/f"])
                .creation_flags(0x08000000)
                .status()
                .map_err(|err| {
                    log_bridge_error("launch_at_login_set", None, err.raw_os_error(), None);
                    "无法更新登录启动设置".to_string()
                })?;
            if st.success() {
                // Remove legacy test-era Run entry so Windows never double-launches StarDive.
                let _ = Command::new(&reg_exe)
                    .args(["delete", RUN_KEY, "/v", LEGACY_RUN_NAME, "/f"])
                    .creation_flags(0x08000000)
                    .status();
            }
            st
        } else {
            for name in [RUN_NAME, LEGACY_RUN_NAME] {
                let _ = Command::new(&reg_exe)
                    .args(["delete", RUN_KEY, "/v", name, "/f"])
                    .creation_flags(0x08000000)
                    .status();
            }
            return Ok(false);
        };
        if !status.success() {
            log_bridge_error("launch_at_login_set", None, None, status.code());
            return Err("无法写入登录启动设置".into());
        }
        return Ok(true);
    }
    let query_matches = |name: &str| -> Result<bool, String> {
        let out = Command::new(&reg_exe)
            .args(["query", RUN_KEY, "/v", name])
            .creation_flags(0x08000000)
            .output()
            .map_err(|err| {
                log_bridge_error("launch_at_login_query", None, err.raw_os_error(), None);
                "无法读取登录启动设置".to_string()
            })?;
        if !out.status.success() {
            return Ok(false);
        }
        let stdout = String::from_utf8_lossy(&out.stdout);
        Ok(stdout.to_ascii_lowercase().contains(&exe_lower))
    };
    if query_matches(RUN_NAME)? {
        return Ok(true);
    }
    if query_matches(LEGACY_RUN_NAME)? {
        // Auto-migrate legacy startup entry to the production "StarDive" value name.
        if Command::new(&reg_exe)
            .args(["add", RUN_KEY, "/v", RUN_NAME, "/t", "REG_SZ", "/d", &expected, "/f"])
            .creation_flags(0x08000000)
            .status()
            .is_ok_and(|s| s.success())
        {
            let _ = Command::new(&reg_exe)
                .args(["delete", RUN_KEY, "/v", LEGACY_RUN_NAME, "/f"])
                .creation_flags(0x08000000)
                .status();
        }
        return Ok(true);
    }
    Ok(false)
}

fn is_valid_release_version(text: &str) -> bool {
    let parts: Vec<&str> = text.split('.').collect();
    if !matches!(parts.len(), 3 | 4) {
        return false;
    }
    parts.iter().all(|part| {
        !part.is_empty()
            && part.len() <= 6
            && part.bytes().all(|b| b.is_ascii_digit())
            && (*part == "0" || !part.starts_with('0'))
    })
}

fn is_allowed_external_url(url: &str) -> bool {
    if matches!(
        url,
        "https://github.com/starixs/StarDive"
            | "https://github.com/starixs/StarDive/blob/main/NOTICE.md"
            | "https://github.com/starixs/StarDive/issues/new?template=bug_report.yml"
            | "https://github.com/starixs/StarDive/issues/new?template=feature_request.yml"
            | "https://github.com/starixs/StarDive/security/advisories/new"
            | "https://github.com/starixs/StarDive/releases"
            | "https://stardive.ai"
            | "https://stardive.ai/download/"
            | "https://stardive.cc"
            | "https://stardive.cc/download/"
            | "https://www.raixis.com"
            | "https://www.starixs.com/downloads/stardive"
            | "https://www.starixs.com/news/stardive"
    ) {
        return true;
    }
    if let Some(tag_ver) = url.strip_prefix("https://github.com/starixs/StarDive/releases/tag/v") {
        return is_valid_release_version(tag_ver);
    }
    false
}

#[tauri::command]
fn open_external(window: WebviewWindow, url: String) -> Result<(), String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    if !is_allowed_external_url(&url) {
        return Err("拒绝打开未授权链接".into());
    }
    let mut cmd = Command::new(system32_exe("rundll32.exe"));
    cmd.args(["url.dll,FileProtocolHandler", &url]);
    spawn_breakaway(&mut cmd, CREATE_NO_WINDOW).map_err(|err| {
        log_bridge_error("open_external_spawn", None, err.raw_os_error(), None);
        "无法打开浏览器".to_string()
    })?;
    Ok(())
}

fn can_open_update_prompt_window(shutting_down: bool) -> bool {
    !shutting_down
}

fn is_update_prompt_locked(state: Option<&Value>) -> bool {
    matches!(
        state.and_then(|v| v.get("stage")).and_then(Value::as_str),
        Some("applying" | "installing")
    )
}

fn validate_update_prompt_action(action: &str) -> Result<&str, String> {
    match action {
        "primary" | "later" | "notes" => Ok(action),
        _ => Err("无效操作".into()),
    }
}

fn is_update_prompt_busy(running_task: bool, task_executing: bool, tray_busy: bool) -> bool {
    running_task || task_executing || tray_busy
}

fn update_prompt_title_for_state(state: Option<&Value>) -> &'static str {
    if state.and_then(|v| v.get("lang")).and_then(Value::as_str) == Some("en") {
        "StarDive Update"
    } else {
        "StarDive 更新"
    }
}

fn update_prompt_payload_seq(payload: Option<&Value>) -> u64 {
    payload
        .and_then(|v| v.get("seq"))
        .and_then(Value::as_u64)
        .unwrap_or(0)
}

fn try_close_update_prompt_store(state: &mut UpdatePromptState) -> Option<u64> {
    if is_update_prompt_locked(state.payload.as_ref()) {
        return None;
    }
    let closed_seq = update_prompt_payload_seq(state.payload.as_ref());
    state.payload = None;
    state.closing = true;
    Some(closed_seq)
}

fn close_update_prompt_store(
    state: &mut UpdatePromptState,
    max_seq: Option<u64>,
    has_window: bool,
) -> bool {
    let current_seq = update_prompt_payload_seq(state.payload.as_ref());
    if let Some(limit) = max_seq
        && current_seq > limit
    {
        return false;
    }
    state.payload = None;
    if has_window {
        state.closing = true;
    }
    true
}

fn on_update_prompt_destroyed(state: &mut UpdatePromptState) -> Option<u64> {
    state.closing = false;
    let residual = state.payload.take()?;
    Some(update_prompt_payload_seq(Some(&residual)))
}

fn try_sync_update_prompt_store(
    state: &mut UpdatePromptState,
    next: Value,
    has_window: bool,
) -> bool {
    if state.closing {
        return false;
    }
    if has_window || (state.creating && state.payload.is_some()) {
        state.payload = Some(next);
        return true;
    }
    false
}

struct UpdatePromptCreatingGuard {
    app: AppHandle,
}

impl Drop for UpdatePromptCreatingGuard {
    fn drop(&mut self) {
        if let Ok(mut guard) = self.app.state::<UpdatePromptStore>().0.lock() {
            guard.creating = false;
        }
    }
}

fn is_update_prompt_busy_now(app: &AppHandle) -> bool {
    let running = app
        .state::<Running>()
        .0
        .lock()
        .map(|g| g.is_some())
        .unwrap_or(true);
    let task_exec = app.state::<session_host::SessionHost>().is_task_executing();
    let tray_busy = app
        .state::<TrayStore>()
        .0
        .lock()
        .map(|t| t.busy)
        .unwrap_or(false);
    is_update_prompt_busy(running, task_exec, tray_busy)
}

#[tauri::command]
fn update_prompt_busy(app: AppHandle, window: WebviewWindow) -> Result<bool, String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    Ok(is_update_prompt_busy_now(&app))
}

#[tauri::command]
async fn show_update_prompt(app: AppHandle, window: WebviewWindow, state: Value) -> Result<Value, String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    if !can_open_update_prompt_window(is_shutting_down()) {
        return Ok(json!({ "shown": false }));
    }
    let stage = state.get("stage").and_then(Value::as_str).unwrap_or("");
    if matches!(stage, "offer" | "ready") && is_update_prompt_busy_now(&app) {
        return Ok(json!({ "shown": false }));
    }
    let title = update_prompt_title_for_state(Some(&state));
    let incoming_seq = update_prompt_payload_seq(Some(&state));
    let existing = {
        let win = app.get_webview_window("update");
        let store = app.state::<UpdatePromptStore>();
        let mut guard = store.0.lock().map_err(|_| "更新弹窗状态异常")?;
        if guard.closing {
            if win.is_some() {
                // Previous window is mid-teardown (between CloseRequested/destroy and WM_DESTROY).
                // Refuse to reuse the dying window so caller retries cleanly once Destroyed fires.
                return Ok(json!({ "shown": false }));
            }
            guard.closing = false;
        }
        if let Some(win) = win {
            guard.payload = Some(state.clone());
            Some(win)
        } else if guard.creating {
            guard.payload = Some(state.clone());
            return Ok(json!({ "shown": true }));
        } else {
            guard.payload = Some(state.clone());
            guard.creating = true;
            None
        }
    };
    if let Some(win) = existing {
        let _ = win.set_title(title);
        let _ = app.emit_to("update", "update-prompt-sync", state);
        let _ = win.unminimize();
        if win.show().is_err() {
            if let Ok(mut guard) = app.state::<UpdatePromptStore>().0.lock()
                && update_prompt_payload_seq(guard.payload.as_ref()) == incoming_seq
            {
                guard.payload = None;
            }
            return Ok(json!({ "shown": false }));
        }
        let _ = win.set_focus();
        return Ok(json!({ "shown": true }));
    }
    let _creating_guard = UpdatePromptCreatingGuard { app: app.clone() };
    let app_build = app.clone();
    let build_res = tauri::async_runtime::spawn_blocking(move || {
        WebviewWindowBuilder::new(&app_build, "update", WebviewUrl::App("update.html".into()))
            .title(title)
            .inner_size(452.0, 292.0)
            .resizable(false)
            .minimizable(false)
            .maximizable(false)
            .closable(true)
            .always_on_top(true)
            .center()
            .visible(true)
            .focused(true)
            .build()
    })
    .await
    .map_err(|_| "创建更新弹窗失败".to_string())?;

    let win = match build_res {
        Ok(win) => win,
        Err(_) => {
            log_bridge_error("show_update_prompt_build", Some("update"), None, None);
            if let Ok(mut guard) = app.state::<UpdatePromptStore>().0.lock() {
                guard.payload = None;
            }
            return Ok(json!({ "shown": false }));
        }
    };

    let latest_payload = app
        .state::<UpdatePromptStore>()
        .0
        .lock()
        .ok()
        .and_then(|g| if g.closing { None } else { g.payload.clone() });
    if is_shutting_down() || latest_payload.is_none() {
        if let Ok(mut guard) = app.state::<UpdatePromptStore>().0.lock() {
            guard.closing = true;
        }
        if win.destroy().is_err()
            && let Ok(mut guard) = app.state::<UpdatePromptStore>().0.lock()
        {
            guard.closing = false;
        }
        return Ok(json!({ "shown": false }));
    }
    if let Some(latest) = latest_payload {
        let _ = win.set_title(update_prompt_title_for_state(Some(&latest)));
        let _ = app.emit_to("update", "update-prompt-sync", latest);
    }
    Ok(json!({ "shown": true }))
}

#[tauri::command]
fn sync_update_prompt(app: AppHandle, window: WebviewWindow, state: Value) -> Result<bool, String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    let title = update_prompt_title_for_state(Some(&state));
    let win = app.get_webview_window("update");
    {
        let store = app.state::<UpdatePromptStore>();
        let mut guard = store.0.lock().map_err(|_| "更新弹窗状态异常")?;
        if !try_sync_update_prompt_store(&mut guard, state.clone(), win.is_some()) {
            return Ok(false);
        }
    }
    if let Some(win) = win {
        let _ = win.set_title(title);
        let _ = app.emit_to("update", "update-prompt-sync", state);
    }
    Ok(true)
}

#[tauri::command]
fn close_update_prompt(
    app: AppHandle,
    window: WebviewWindow,
    max_seq: Option<u64>,
) -> Result<(), String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    let win_to_destroy = {
        let win = app.get_webview_window("update");
        let store = app.state::<UpdatePromptStore>();
        let mut guard = store.0.lock().map_err(|_| "更新弹窗状态异常")?;
        if !close_update_prompt_store(&mut guard, max_seq, win.is_some()) {
            return Ok(());
        }
        win
    };
    if let Some(win) = win_to_destroy
        && win.destroy().is_err()
        && let Ok(mut guard) = app.state::<UpdatePromptStore>().0.lock()
    {
        guard.closing = false;
    }
    Ok(())
}

#[tauri::command]
fn update_prompt_state(app: AppHandle, window: WebviewWindow) -> Result<Option<Value>, String> {
    if window.label() != "update" {
        return Err("拒绝请求".into());
    }
    app.state::<UpdatePromptStore>()
        .0
        .lock()
        .map(|g| g.payload.clone())
        .map_err(|_| "更新弹窗状态异常".into())
}

#[tauri::command]
fn update_prompt_action(app: AppHandle, window: WebviewWindow, action: String) -> Result<(), String> {
    if window.label() != "update" {
        return Err("拒绝请求".into());
    }
    let validated = validate_update_prompt_action(&action)?;
    let _ = app.emit_to("main", "update-prompt-action", json!({ "action": validated }));
    Ok(())
}

#[tauri::command]
async fn install_update(app: AppHandle, window: WebviewWindow, version: String) -> Result<(), String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    ensure_upgrade_version(&version, env!("CARGO_PKG_VERSION"))?;
    {
        let runtime = app.state::<Running>();
        let lock = runtime.0.lock().map_err(|_| "任务状态异常")?;
        if lock.is_some() || app.state::<session_host::SessionHost>().is_busy() {
            return Err("请先停止当前任务或通话后再安装更新".into());
        }
    }
    let ver = version.clone();
    let installer = tauri::async_runtime::spawn_blocking(move || -> Result<PathBuf, String> {
        let home = service_home_dir().ok_or("无法确定本机用户目录")?;
        let dir = home.join(".stardive").join("updates").join(&ver);
        let exe = dir.join("StarDive-windows-x64.exe");
        let receipt_path = dir.join("verified.json");
        if !exe.is_file() || !receipt_path.is_file() {
            return Err("未找到已验证的安装包，请重新下载".into());
        }
        let receipt: Value = serde_json::from_str(&std::fs::read_to_string(&receipt_path).map_err(|_| "更新校验记录已损坏")?)
            .map_err(|_| "更新校验记录已损坏")?;
        let expected_sha = receipt["sha256"].as_str().ok_or("缺少校验摘要")?;
        if receipt["version"].as_str() != Some(ver.as_str()) {
            return Err("安装包版本与记录不一致".into());
        }
        let script = "$ErrorActionPreference='Stop';\
            $h=(Get-FileHash -Algorithm SHA256 -LiteralPath $env:STARDIVE_INSTALLER).Hash.ToLowerInvariant();\
            if($h -cne $env:STARDIVE_SHA256){exit 1};\
            $s=Get-AuthenticodeSignature -LiteralPath $env:STARDIVE_INSTALLER;\
            if($s.Status -ne 'Valid' -or !$s.TimeStamperCertificate -or \
               $s.SignerCertificate.GetNameInfo('SimpleName',$false) -cne 'Beijing Starixs Technology Co., Ltd'){exit 2};\
            if((Get-Item -LiteralPath $env:STARDIVE_INSTALLER).VersionInfo.FileVersion -ne ($env:STARDIVE_VERSION + '.0')){exit 3};\
            exit 0";
        let ps = PathBuf::from(std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into()))
            .join("System32\\WindowsPowerShell\\v1.0\\powershell.exe");
        let status = Command::new(ps)
            .args(["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script])
            .env("STARDIVE_INSTALLER", &exe)
            .env("STARDIVE_SHA256", expected_sha)
            .env("STARDIVE_VERSION", &ver)
            .creation_flags(0x08000000)
            .status()
            .map_err(|err| {
                log_bridge_error("update_verify_spawn", None, err.raw_os_error(), None);
                "无法验证安装包签名".to_string()
            })?;
        if !status.success() {
            log_bridge_error("update_verify_failed", None, None, status.code());
            return Err("安装包签名或完整性复验失败，已取消安装".into());
        }
        Ok(exe)
    })
    .await
    .map_err(|_| "验证安装包时发生异常")??;
    if let Some(home) = service_home_dir() {
        let _ = update_cleanup::record_pending_installer_update(&home, env!("CARGO_PKG_VERSION"), &version);
    }
    // Release resident Python Brain and active bridge/audio handles BEFORE spawning
    // the overwrite installer so `brain\python\python.exe` is unlocked on entry.
    let pre_stop_app = app.clone();
    let _ = tauri::async_runtime::spawn_blocking(move || {
        pre_stop_app.state::<session_host::SessionHost>().stop_active();
        pre_stop_app.state::<native_audio::NativeAudioService>().stop(None);
        notify_stop(&pre_stop_app);
        pre_stop_app.state::<brain_manager::BrainManager>().stop_resident();
    })
    .await;
    let mut installer_cmd = Command::new(&installer);
    installer_cmd.arg(format!("/WAITPID={}", std::process::id()));
    installer_cmd.current_dir(installer.parent().ok_or("无法定位更新目录")?);
    spawn_breakaway(&mut installer_cmd, 0).map_err(|err| {
        log_bridge_error("update_installer_spawn", None, err.raw_os_error(), None);
        "无法启动安装向导".to_string()
    })?;
    if !SHUTTING_DOWN.swap(true, Ordering::AcqRel) {
        shutdown_app_services(&app);
    }
    app.exit(0);
    Ok(())
}

#[tauri::command]
fn verify_endpoints(
    window: WebviewWindow,
    provider_base_urls: Value,
    signature: Option<String>,
) -> Result<Value, String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    if official_build() {
        return Ok(json!({
            "valid": true,
            "tampered": false,
            "migrated": false,
            "signature": "",
            "providerBaseUrls": {},
        }));
    }
    let home = service_home_dir().ok_or("无法定位本机服务目录")?;
    let res = endpoint_integrity::verify_or_migrate_startup(&home, &provider_base_urls, signature.as_deref());
    if res["tampered"].as_bool() == Some(true) {
        log_bridge_note("WARNING", "endpoint_integrity_tamper_reset", None, None, None);
    }
    Ok(res)
}

#[tauri::command]
fn seal_endpoints(window: WebviewWindow, provider_base_urls: Value) -> Result<Value, String> {
    if window.label() != "main" || official_build() {
        return Err("拒绝请求".into());
    }
    let home = service_home_dir().ok_or("无法定位本机服务目录")?;
    endpoint_integrity::seal_from_settings(&home, &provider_base_urls)
}

#[tauri::command]
async fn request(app: AppHandle, window: WebviewWindow, req: Value) -> Result<Value, String> {
    if !matches!(window.label(), "main" | "island")
        || (req["op"].as_str().is_some_and(key_operation) && window.label() != "main")
        || (matches!(req["op"].as_str(), Some("voice" | "live"))
            && (window.label() != "island" || !island::is_hwnd_visible(&window)))
        || (req["op"] == "task"
            && (window.label() != "island"
                || !island::is_hwnd_visible(&window)
                || req["text"]
                    .as_str()
                    .is_none_or(|s| s.trim().is_empty() || s.chars().count() > 2000)))
        || (matches!(
            req["op"].as_str(),
            Some(
                "memory"
                    | "login"
                    | "recharge"
                    | "logout"
                    | "voice_profile"
                    | "mic_profile"
                    | "notes"
                    | "speaker"
                    | "asr_model"
                    | "version_info"
                    | "update_check"
                    | "update_apply"
                    | "update_download"
                    | "history"
                    | "diagnostic_report"
                    | "feedback_qr"
                    | "feedback_submit"
            )
        ) && window.label() != "main")
    {
        return Err("拒绝请求".into());
    }
    if req["op"] == "funnel" {
        if !official_build() {
            return Err("开源自编译版仅支持自有密钥或本地模型，不提供锐识账号服务。".into());
        }
        let mode = funnel::share_mode(window.label(), &req).ok_or("拒绝请求")?;
        let profile = app.state::<session_host::SessionHost>().cached_raixis_profile();
        funnel::report(&app, profile.as_ref(), "raixis", funnel::Stage::Share, mode);
        return Ok(Value::Null);
    }
    let reservation = if matches!(req["op"].as_str(), Some("task" | "voice" | "live")) {
        Some(app.state::<session_host::SessionHost>().reserve(app.clone())?)
    } else {
        None
    };
    tauri::async_runtime::spawn_blocking(move || {
        if let Some(r) = &reservation {
            r.monitor(req["mode"] == "background")?;
        }
        let account = matches!(req["op"].as_str(), Some("whoami" | "login"));
        let mut result = execute(app, req, reservation.as_ref())?;
        if account && let Some(fields) = result.as_object_mut() {
            fields.remove("funnelKey");
        }
        Ok(result)
    })
    .await
    .map_err(|_| "本机服务中断")?
}

fn main() {
    // Migrate legacy WebView2 profile folder before Tauri initializes WebView2 so upgrading
    // users keep localStorage preferences, shortcuts, and onboarding state.
    let first_webview_launch = std::env::var_os("LOCALAPPDATA").map(PathBuf::from).is_some_and(|p| {
        let _ = brain_manager::migrate_legacy_webview_profile(&p);
        !p.join(brain_manager::WEBVIEW_PROFILE_DIR).exists() && !p.join(brain_manager::SERVICE_APP_DIR).exists()
    });
    let overlay_indicator = native_overlay::allocate_overlay_indicator();
    native_overlay::register_active_overlay_indicator(overlay_indicator);
    let overlay_service = native_overlay::NativeOverlayService::spawn(true, Some(overlay_indicator));
    let child_job = ChildJob::create().map(Arc::new);
    let mut brain_manager = brain_manager::BrainManager::for_desktop(official_build());
    if let Some(job) = child_job.clone() {
        brain_manager = brain_manager.with_child_assign(Arc::new(move |child| {
            if let Err(hr) = job.assign(child) {
                log_bridge_note("WARNING", "brain_job_assign_failed", None, Some(hr), None);
            }
        }));
    }
    let app = tauri::Builder::default()
        .manage(Running::default())
        .manage(IslandActivity::default())
        .manage(funnel::Funnel::default())
        .manage(ActiveChild::default())
        .manage(ChildJobState(child_job))
        .manage(BridgeControlWriter::default())
        .manage(brain_manager)
        .manage(OverlayVisibility::default())
        .manage(overlay_service.clone())
        .manage(session_host::SessionHost::new(official_build(), overlay_service))
        .manage(NativeMicGate::default())
        .manage(native_audio::NativeAudioService::new())
        .manage(answer::Answer::default())
        .manage(island::HitArea::default())
        .manage(island::FocusTracker::default())
        .manage(TrayStore::default())
        .manage(UpdatePromptStore::default())
        .manage(IslandPositions(Mutex::new(load_island_positions())))
        .manage(PinnedDragPos::default())
        .plugin(tauri_plugin_single_instance::init(|app, _, _| {
            if let Some(update_win) = app.get_webview_window("update") {
                let _ = update_win.unminimize();
                let _ = update_win.show();
                let _ = update_win.set_focus();
            } else if app
                .get_webview_window("main")
                .is_some_and(|w| island::is_hwnd_visible(&w))
            {
                show(app, "main");
            } else {
                let island_was_visible = app
                    .get_webview_window("island")
                    .is_some_and(|w| island::is_hwnd_visible(&w));
                wake_island_no_activate(app, true);
                if island_was_visible {
                    let _ = app.emit_to("main", "island-opened", ());
                }
            }
        }))
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, _, event| {
                    if event.state() == ShortcutState::Pressed {
                        let _ = panel_inner(app.clone(), "input");
                    }
                })
                .build(),
        )
        .invoke_handler(tauri::generate_handler![
            request,
            journal::journal_ui,
            journal_enabled,
            panel,
            confirm_reply,
            confirm_text_reply,
            ui_action,
            answer_insert,
            island_resize,
            pinned_layout,
            answer::answer_available,
            answer::answer_publish,
            answer::answer_current,
            answer::answer_copy_value,
            answer::answer_event,
            set_overlay_visible,
            set_voice_shortcut,
            set_task_shortcut,
            set_voice_shortcut_suspended,
            island::island_shape,
            island::island_focus,
            official_build,
            verify_endpoints,
            seal_endpoints,
            island_activity,
            sync_tray_state,
            copy_clipboard_text,
            launch_at_login,
            open_external,
            update_prompt_busy,
            show_update_prompt,
            sync_update_prompt,
            close_update_prompt,
            update_prompt_state,
            update_prompt_action,
            install_update,
            live_pcm,
            live_audio,
            live_playback,
            live_text,
            native_mic_devices,
            native_mic_start,
            native_mic_gate,
            native_mic_stop,
        ])
        .setup(move |app| {
            MAIN_THREAD_ID.store(current_tid(), Ordering::Release);
            let handle = app.handle().clone();
            {
                let ui_handle = handle.clone();
                freefall_windows::win::monitor::register_overlay_style_dispatcher(Arc::new(move |hwnds, notify| {
                    let _ = ui_handle.run_on_main_thread(move || {
                        for hwnd in hwnds {
                            freefall_windows::win::monitor::sync_overlay_click_through_on_owner_thread(hwnd);
                        }
                        if let Some(done) = notify {
                            done();
                        }
                    });
                }));
            }
            if let Some(main_win) = handle.get_webview_window("main") {
                let was_vis = island::is_hwnd_visible(&main_win);
                let guarded = island::install_main_visibility_guard(&main_win);
                log_bridge_note(
                    "INFO",
                    "startup_main_vis",
                    Some(if guarded { "guarded" } else { "unguarded" }),
                    None,
                    Some(i64::from(was_vis)),
                );
                island::hide_main_window(&main_win);
                if first_webview_launch {
                    show(&handle, "main");
                }
            }
            let island = app.get_webview_window("island").unwrap();
            if let Ok(raw) = island.hwnd() {
                freefall_windows::win::monitor::set_island_window(raw.0 as isize);
            }
            if let Some(m) = island.primary_monitor()? {
                place_island_on_monitor(&handle, &island, &m, true);
            }
            let initial_tray = TrayState::default();
            let menu = build_tray_menu(&handle, &initial_tray)?;
            TrayIconBuilder::with_id(TRAY_ID)
                .tooltip("StarDive")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .icon(app.default_window_icon().unwrap().clone())
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        let app = tray.app_handle();
                        if app
                            .get_webview_window("island")
                            .is_some_and(|w| island::is_hwnd_visible(&w))
                        {
                            let _ = app.emit_to("island", "island-tray-toggle", ());
                        } else {
                            let _ = panel_inner(app.clone(), "invoke-island");
                        }
                    }
                })
                .on_menu_event(|app, e| {
                    let id = e.id().as_ref();
                    let mapped = if id == "wake-island" { "invoke-island" } else { id };
                    let _ = panel_inner(app.clone(), mapped);
                })
                .build(app)?;
            // Official unified mode retires Ctrl+Shift+Space (Mac main.swift parity);
            // only register the legacy open-command-box shortcut in open-source builds.
            if !official_build()
                && handle.global_shortcut().register("Ctrl+Shift+Space").is_err()
                && let Some(main_win) = handle.get_webview_window("main")
            {
                let _ = main_win.set_title("StarDive · 指令快捷键已占用");
            }
            let voice_handle = handle.clone();
            voice_shortcut::start(move |kind| match kind {
                voice_shortcut::TriggerKind::VoiceToggle => {
                    wake_island_no_activate(&voice_handle, true);
                    let _ = voice_handle.emit_to("island", "voice-toggle", ());
                }
                voice_shortcut::TriggerKind::StopTask => {
                    let _ = voice_handle.state::<session_host::SessionHost>().stop_task_only();
                    let _ = voice_handle.emit_to("island", "task-stop", ());
                }
            });
            let lock_handle = handle.clone();
            session_lock::start(move |event| {
                let unavailable = lock_handle
                    .state::<session_host::SessionHost>()
                    .apply_system_availability(event);
                match event {
                    session_lock::SystemAvailabilityEvent::Unavailable(reason) => {
                        log_bridge_note("INFO", "session_lock_stop", Some(reason), None, None);
                        let normalized = if reason == "display_off" { "display_off" } else { "lock" };
                        let active = lock_handle
                            .state::<session_host::SessionHost>()
                            .stop_active_with_reason(Some(normalized));
                        if !active {
                            let local_active = lock_handle.state::<IslandActivity>().0.load(Ordering::Acquire)
                                || lock_handle.state::<NativeMicGate>().open.load(Ordering::Acquire)
                                || lock_handle
                                    .state::<TrayStore>()
                                    .0
                                    .lock()
                                    .is_ok_and(|t| t.live || t.busy)
                                || lock_handle.state::<Running>().0.lock().is_ok_and(|r| r.is_some());
                            if !local_active {
                                return;
                            }
                            let notice = if normalized == "display_off" {
                                "已停止：显示器已关闭，已自动暂停聆听。"
                            } else {
                                "已停止：系统锁屏或休眠，已自动停止聆听。"
                            };
                            cancel_local(&lock_handle, Some(notice));
                            let bg = lock_handle.clone();
                            let _ = std::thread::Builder::new()
                                .name("stardive-lock-stop".into())
                                .spawn(move || notify_stop(&bg));
                        }
                    }
                    session_lock::SystemAvailabilityEvent::Available(reason) => {
                        log_bridge_note(
                            "INFO",
                            "session_lock_available",
                            Some(reason),
                            None,
                            Some(i64::from(unavailable)),
                        );
                    }
                }
            });
            sync_overlay_visibility(&handle);
            let _ = std::thread::Builder::new()
                .name("stardive-update-cleanup".into())
                .spawn(|| {
                    if let Some(home) = service_home_dir() {
                        let report =
                            update_cleanup::reclaim_completed_update_artifacts(&home, env!("CARGO_PKG_VERSION"));
                        if let Some((_from, to)) = report.completed_upgrade {
                            log_bridge_note("INFO", "update_completed", Some(&to), None, None);
                        }
                        if !report.pruned_versions.is_empty() {
                            log_bridge_note(
                                "INFO",
                                "update_cache_pruned",
                                None,
                                None,
                                Some(report.pruned_versions.len() as i64),
                            );
                        }
                    }
                    if let Ok(exe) = std::env::current_exe()
                        && let Some(install_dir) = exe.parent()
                        && update_cleanup::reclaim_discarded_rollback_dir(install_dir)
                    {
                        log_bridge_note("INFO", "rollback_dir_reclaimed", None, None, None);
                    }
                });
            island::start(island.clone())?;
            let _ = island::show_no_activate(&island);
            Ok(())
        })
        .on_window_event(|window, event| {
            if window.label() == "pinned"
                && let tauri::WindowEvent::Moved(pos) = event
                && !PROGRAMMATIC_PINNED_MOVE.load(Ordering::Acquire)
                && window
                    .app_handle()
                    .get_webview_window("pinned")
                    .is_some_and(|w| island::is_hwnd_visible(&w))
                && let Ok(mut slot) = window.app_handle().state::<PinnedDragPos>().0.lock()
            {
                *slot = Some((pos.x, pos.y));
            }
            if window.label() == "island" {
                match event {
                    tauri::WindowEvent::Moved(pos) => {
                        if island::is_dragging()
                            && !PROGRAMMATIC_ISLAND_MOVE.load(Ordering::Acquire)
                            && !island::is_typing_active()
                            && window
                                .app_handle()
                                .get_webview_window("island")
                                .is_some_and(|w| island::is_hwnd_visible(&w))
                            && let Ok(size) = window.outer_size()
                        {
                            let (w, h) = (size.width as i32, size.height as i32);
                            // Allow live custom-position UI feedback during active drag;
                            // `WM_EXITSIZEMOVE` -> `finalize_island_drag` is the single authoritative
                            // persistence & 8pt snap-back commit point.
                            let target_m = monitor_containing_point(window, pos.x + w / 2, pos.y + h / 2)
                                .or_else(|| window.current_monitor().ok().flatten())
                                .or_else(|| window.primary_monitor().ok().flatten());
                            if let Some(m) = target_m {
                                let area = monitor_work_area(&m);
                                let offset = compute_island_offset(area, m.scale_factor(), pos.x, pos.y, w, h);
                                let app = window.app_handle();
                                let _ = app.emit_to("island", "island-moved", json!({"custom": offset.is_some()}));
                            }
                        }
                        let _ = answer::position(window.app_handle());
                    }
                    tauri::WindowEvent::ScaleFactorChanged { .. } if !island::is_dragging() => {
                        let handle = window.app_handle().clone();
                        let _ = window.app_handle().run_on_main_thread(move || {
                            reapply_island_placement(&handle);
                        });
                    }
                    _ => {}
                }
            }
            if let tauri::WindowEvent::Destroyed = event
                && window.label() == "update"
            {
                let residual_seq = window
                    .app_handle()
                    .state::<UpdatePromptStore>()
                    .0
                    .lock()
                    .ok()
                    .and_then(|mut guard| on_update_prompt_destroyed(&mut guard));
                if let Some(seq) = residual_seq {
                    let _ = window
                        .app_handle()
                        .emit_to("main", "update-prompt-closed", json!({ "seq": seq }));
                }
                return;
            }
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == "update" {
                    let closed_seq = window
                        .app_handle()
                        .state::<UpdatePromptStore>()
                        .0
                        .lock()
                        .ok()
                        .and_then(|mut guard| try_close_update_prompt_store(&mut guard));
                    let Some(seq) = closed_seq else {
                        api.prevent_close();
                        return;
                    };
                    let _ = window
                        .app_handle()
                        .emit_to("main", "update-prompt-closed", json!({ "seq": seq }));
                    return;
                }
                api.prevent_close();
                if window.label() == "answer" {
                    let _ = window.app_handle().emit_to("island", "answer_escape", ());
                    return;
                }
                if window.label() == "island" {
                    stop(window.app_handle());
                    hide_island_window(window.app_handle(), true);
                    return;
                } else if window.label() == "pinned" {
                    if let Some(pinned_wv) = window.app_handle().get_webview_window("pinned") {
                        island::hide_no_activate(&pinned_wv);
                    }
                    return;
                } else if window.label() == "main" {
                    voice_shortcut::set_suspended(false);
                    let _ = window.emit("cancel-recording", ());
                    if let Some(main_wv) = window.app_handle().get_webview_window("main") {
                        island::hide_main_window(&main_wv);
                    } else {
                        let _ = window.hide();
                    }
                    window
                        .app_handle()
                        .state::<island::FocusTracker>()
                        .restore_external_focus(None);
                    return;
                }
                let _ = window.hide();
            }
        })
        .build(tauri::generate_context!())
        .expect("StarDive WebView2");
    app.run(|app_handle, event| {
        if matches!(event, tauri::RunEvent::Ready)
            && !island::main_show_allowed()
            && let Some(main_win) = app_handle.get_webview_window("main")
        {
            let ready_vis = island::is_hwnd_visible(&main_win);
            log_bridge_note(
                "INFO",
                "startup_main_vis",
                Some("ready"),
                None,
                Some(i64::from(ready_vis)),
            );
            island::hide_main_window(&main_win);
        }
        if matches!(event, tauri::RunEvent::Exit | tauri::RunEvent::ExitRequested { .. })
            && !SHUTTING_DOWN.swap(true, Ordering::AcqRel)
        {
            shutdown_app_services(app_handle);
        }
    });
}

#[cfg(test)]
mod overlay_tests {
    use super::*;

    #[test]
    fn visibility_request_before_overlay_setup() {
        let app = tauri::Builder::default()
            .any_thread()
            .manage(OverlayVisibility::default())
            .build(tauri::generate_context!())
            .unwrap();
        let handle = app.handle();
        let visible = || handle.state::<OverlayVisibility>().0.load(Ordering::Acquire);
        assert!(!visible());
        apply_overlay_visibility(handle, false);
        apply_overlay_visibility(handle, true);
        assert!(!sync_overlay_visibility(handle));
        clear_overlay(handle);

        let overlay = native_overlay::NativeOverlayService::spawn(true, None);
        assert_ne!(overlay.indicator().get(), 0);
        assert_eq!(native_overlay::active_overlay_indicator(), Some(overlay.indicator()));
        app.manage(overlay);
        assert!(sync_overlay_visibility(handle));
        assert!(visible());
        apply_overlay_visibility(handle, false);
        assert!(!visible());
    }

    #[test]
    fn settings_window_is_not_content_protected_in_tauri_config() {
        let conf: Value = serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
        let windows = conf["app"]["windows"].as_array().unwrap();
        let protected = |label: &str| {
            windows
                .iter()
                .find(|w| w["label"].as_str() == Some(label))
                .and_then(|w| w["contentProtected"].as_bool())
        };
        assert_eq!(protected("main"), Some(false));
        assert_eq!(protected("island"), Some(true));
        assert_eq!(protected("answer"), Some(true));
        assert_eq!(protected("ink"), None);
    }

    #[test]
    fn main_window_starts_hidden_without_initial_focus() {
        let conf: Value = serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
        let windows = conf["app"]["windows"].as_array().unwrap();
        let main = windows
            .iter()
            .find(|w| w["label"].as_str() == Some("main"))
            .expect("missing main window");
        assert_eq!(main["visible"].as_bool(), Some(false), "main must start hidden");
        assert_eq!(
            main["focus"].as_bool(),
            Some(false),
            "main must disable initial focus so wry does not MoveFocus() an unpainted hidden window at startup"
        );
        assert_ne!(
            main.get("focusable").and_then(|v| v.as_bool()),
            Some(false),
            "main must remain focusable when opened later"
        );
    }

    #[test]
    fn overlay_windows_and_capabilities_are_wired_for_corner_answer() {
        let conf: Value = serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
        let windows = conf["app"]["windows"].as_array().unwrap();
        let pos = |label: &str| windows.iter().position(|w| w["label"].as_str() == Some(label));
        let island_idx = pos("island").expect("missing island window");
        let answer_idx = pos("answer").expect("missing answer window");
        let pinned_idx = pos("pinned").expect("missing pinned window");
        assert!(
            answer_idx < island_idx && pinned_idx < island_idx,
            "answer ({answer_idx}) and pinned ({pinned_idx}) must precede island ({island_idx}) in tauri.conf.json so island cannot race answer_available at boot"
        );
        for label in ["island", "answer", "pinned"] {
            let win = windows
                .iter()
                .find(|w| w["label"].as_str() == Some(label))
                .unwrap_or_else(|| panic!("missing overlay window {label}"));
            assert_eq!(win["visible"].as_bool(), Some(false), "{label} must start hidden");
            assert_eq!(win["alwaysOnTop"].as_bool(), Some(true), "{label} must be alwaysOnTop");
            assert_eq!(win["focusable"].as_bool(), Some(false), "{label} must be non-focusable");
            assert_eq!(win["transparent"].as_bool(), Some(true), "{label} must be transparent");
        }
        let default_cap: Value = serde_json::from_str(include_str!("../capabilities/default.json")).unwrap();
        let answer_cap: Value = serde_json::from_str(include_str!("../capabilities/answer.json")).unwrap();
        assert!(
            default_cap["windows"]
                .as_array()
                .unwrap()
                .iter()
                .any(|v| v.as_str() == Some("island"))
        );
        assert!(
            answer_cap["windows"]
                .as_array()
                .unwrap()
                .iter()
                .any(|v| v.as_str() == Some("answer"))
        );
        assert!(
            answer_cap["permissions"]
                .as_array()
                .unwrap()
                .iter()
                .any(|v| v.as_str() == Some("core:event:allow-listen"))
        );
    }
}

#[cfg(test)]
mod shell_tests {
    use super::*;

    #[test]
    fn webview_pcm_accepts_only_one_complete_live_frame() {
        let packet = "A".repeat(1280);
        assert_eq!(
            decode_base64_pcm(&packet).unwrap(),
            vec![0; freefall_windows::audio::LIVE_PACKET_BYTES]
        );
        assert!(decode_base64_pcm(&"A".repeat(2732)).is_none());
        assert!(decode_base64_pcm(&packet[..1276]).is_none());
        assert!(decode_base64_pcm(&format!("{}=", &packet[..1279])).is_none());
        assert!(decode_base64_pcm(&format!("!{}", &packet[1..])).is_none());
    }

    #[test]
    fn spawn_breakaway_adds_flag_and_retries_only_on_access_denied() {
        let mut seen = Vec::new();
        let ok = spawn_breakaway_with(CREATE_NO_WINDOW, |flags| {
            seen.push(flags);
            Ok("launched")
        });
        assert_eq!(ok.unwrap(), "launched");
        assert_eq!(seen, vec![CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB]);

        let mut seen = Vec::new();
        let fallback = spawn_breakaway_with(CREATE_NO_WINDOW, |flags| {
            seen.push(flags);
            if flags & CREATE_BREAKAWAY_FROM_JOB != 0 {
                Err(std::io::Error::from_raw_os_error(ERROR_ACCESS_DENIED))
            } else {
                Ok("fallback")
            }
        });
        assert_eq!(fallback.unwrap(), "fallback");
        assert_eq!(
            seen,
            vec![CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB, CREATE_NO_WINDOW]
        );

        let mut seen = Vec::new();
        let other_err = spawn_breakaway_with(0, |flags| -> std::io::Result<()> {
            seen.push(flags);
            Err(std::io::Error::from_raw_os_error(2))
        });
        assert_eq!(other_err.unwrap_err().raw_os_error(), Some(2));
        assert_eq!(seen, vec![CREATE_BREAKAWAY_FROM_JOB]);
    }

    #[test]
    fn settings_pipe_is_bounded_and_discards_previous_session_controls() {
        let mut q = BridgeControlQueue::default();
        assert_eq!(q.push_control("stale".into()), (false, false));
        q.activate_session();
        for n in 0..=BRIDGE_CONTROL_QUEUE_CAP {
            assert_eq!(q.push_control(n.to_string()), (true, n == BRIDGE_CONTROL_QUEUE_CAP));
        }
        assert_eq!(q.next_control().as_deref(), Some("1"));
        assert_eq!(q.deactivate_session(), 1);
        q.activate_session();
        assert!(q.next_control().is_none());
    }

    #[test]
    fn open_external_allowlist_permits_release_tags_and_blocks_traversal_or_injection() {
        for ok in [
            "https://github.com/starixs/StarDive",
            "https://github.com/starixs/StarDive/blob/main/NOTICE.md",
            "https://github.com/starixs/StarDive/issues/new?template=bug_report.yml",
            "https://github.com/starixs/StarDive/releases",
            "https://github.com/starixs/StarDive/releases/tag/v0.0.26",
            "https://github.com/starixs/StarDive/releases/tag/v0.0.26.1",
            "https://www.raixis.com",
            "https://stardive.ai",
            "https://stardive.ai/download/",
            "https://stardive.cc",
            "https://stardive.cc/download/",
            "https://www.starixs.com/downloads/stardive",
            "https://www.starixs.com/news/stardive",
        ] {
            assert!(is_allowed_external_url(ok), "expected allowed: {ok}");
        }
        let bad_userinfo = format!("https://user:pass{}github.com/starixs/StarDive/releases", "@");
        for bad in [
            "http://github.com/starixs/StarDive/releases",
            bad_userinfo.as_str(),
            "https://github.com/starixs/StarDive/releases/tag/v0.0.26/../../evil",
            "https://github.com/starixs/StarDive/releases/tag/v0.0.26?foo=bar",
            "https://github.com/starixs/StarDive/releases/tag/v0.0.26#frag",
            "https://github.com/starixs/StarDive/releases/tag/v0.0.26%2f..",
            "https://github.com/starixs/StarDive/releases/tag/v01.0.0",
            "https://github.com/starixs/StarDive/releases/tag/latest",
            "https://evil.example/starixs/StarDive/releases",
            "",
        ] {
            assert!(!is_allowed_external_url(bad), "expected rejected: {bad}");
        }
    }

    #[test]
    fn install_update_rejects_downgrade_same_and_malformed_versions() {
        assert_eq!(parse_semver3("0.0.26"), Ok((0, 0, 26)));
        assert_eq!(ensure_upgrade_version("0.0.27", "0.0.26"), Ok((0, 0, 27)));
        assert_eq!(ensure_upgrade_version("0.1.0", "0.0.26"), Ok((0, 1, 0)));
        assert_eq!(ensure_upgrade_version("1.0.0", "0.99.99"), Ok((1, 0, 0)));

        // Reject equal and older versions (downgrade protection).
        assert!(ensure_upgrade_version("0.0.26", "0.0.26").is_err());
        assert!(ensure_upgrade_version("0.0.25", "0.0.26").is_err());
        assert!(ensure_upgrade_version("0.0.0", "0.0.26").is_err());
        assert!(ensure_upgrade_version("0.0.9", "0.0.10").is_err());

        // Reject malformed, leading-zero, whitespace, and path-like strings.
        for bad in [
            "",
            "0.0",
            "0.0.27.1",
            "01.0.0",
            "0.01.0",
            "0.0.01",
            " 0.0.27",
            "0.0.27 ",
            "../0.0.27",
            "0.0.27-rc1",
            "v0.0.27",
        ] {
            assert!(
                ensure_upgrade_version(bad, "0.0.26").is_err(),
                "expected {bad:?} to fail"
            );
        }
        assert!(ensure_upgrade_version(env!("CARGO_PKG_VERSION"), env!("CARGO_PKG_VERSION")).is_err());
    }

    #[test]
    fn standalone_update_prompt_helpers_enforce_lock_actions_busy_and_capability() {
        assert!(can_open_update_prompt_window(false));
        assert!(!can_open_update_prompt_window(true));

        assert!(!is_update_prompt_locked(None));
        for stage in ["offer", "downloading", "ready", "done"] {
            assert!(
                !is_update_prompt_locked(Some(&json!({"stage": stage}))),
                "stage {stage} must allow dismissal"
            );
        }
        for stage in ["applying", "installing"] {
            assert!(
                is_update_prompt_locked(Some(&json!({"stage": stage}))),
                "stage {stage} must lock window dismissal"
            );
        }

        for ok_action in ["primary", "later", "notes"] {
            assert_eq!(validate_update_prompt_action(ok_action).unwrap(), ok_action);
        }
        for bad_action in ["", "close", "install", "quit", "settings"] {
            assert!(validate_update_prompt_action(bad_action).is_err());
        }

        // Idle hands-free listening (no running subprocess, task_executing=false, tray_busy=false)
        // must NOT suppress automatic update prompts.
        assert!(!is_update_prompt_busy(false, false, false));
        assert!(is_update_prompt_busy(true, false, false));
        assert!(is_update_prompt_busy(false, true, false));
        assert!(is_update_prompt_busy(false, false, true));

        assert_eq!(update_prompt_title_for_state(None), "StarDive 更新");
        assert_eq!(
            update_prompt_title_for_state(Some(&json!({"lang": "zh-Hans"}))),
            "StarDive 更新"
        );
        assert_eq!(
            update_prompt_title_for_state(Some(&json!({"lang": "en"}))),
            "StarDive Update"
        );

        // Single-lock CloseRequested / Destroyed / sequenced close / sync state transitions.
        let mut store = UpdatePromptState {
            payload: Some(json!({"seq": 7, "stage": "applying"})),
            creating: false,
            closing: false,
        };
        assert_eq!(try_close_update_prompt_store(&mut store), None);
        assert!(store.payload.is_some());
        assert!(!store.closing);

        store.payload = Some(json!({"seq": 8, "stage": "downloading"}));
        assert_eq!(try_close_update_prompt_store(&mut store), Some(8));
        assert!(store.payload.is_none());
        assert!(store.closing);
        // While closing, sync must refuse to resurrect payload; Destroyed clears closing without duplicate seq.
        assert!(!try_sync_update_prompt_store(&mut store, json!({"seq": 9, "stage": "downloading"}), true));
        assert!(store.payload.is_none());
        assert_eq!(on_update_prompt_destroyed(&mut store), None);
        assert!(!store.closing);

        // Stale close_update_prompt(max_seq) must not clear a newer window; matching max_seq closes & marks closing.
        store.payload = Some(json!({"seq": 12, "stage": "ready"}));
        assert!(!close_update_prompt_store(&mut store, Some(10), true));
        assert!(store.payload.is_some());
        assert!(!store.closing);
        assert!(close_update_prompt_store(&mut store, Some(12), true));
        assert!(store.payload.is_none());
        assert!(store.closing);
        assert_eq!(on_update_prompt_destroyed(&mut store), None);
        assert!(!store.closing);

        // Unexpected Destroyed while payload is still present emits residual seq so main never wedges.
        store.payload = Some(json!({"seq": 15, "stage": "ready"}));
        assert_eq!(on_update_prompt_destroyed(&mut store), Some(15));
        assert!(store.payload.is_none());
        assert!(!store.closing);

        // Sync while creating with cleared payload (aborted build) must not resurrect payload; active creating sync succeeds.
        store.creating = true;
        store.payload = None;
        assert!(!try_sync_update_prompt_store(&mut store, json!({"seq": 16, "stage": "downloading"}), false));
        assert!(store.payload.is_none());
        store.payload = Some(json!({"seq": 16, "stage": "offer"}));
        assert!(try_sync_update_prompt_store(&mut store, json!({"seq": 17, "stage": "downloading"}), false));
        assert_eq!(update_prompt_payload_seq(store.payload.as_ref()), 17);
        store.creating = false;

        // Standalone update window is created on demand (not pre-allocated in tauri.conf.json)
        // and scoped to its own minimal event capability.
        let conf: Value = serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
        let windows = conf["app"]["windows"].as_array().unwrap();
        assert!(
            !windows.iter().any(|w| w["label"].as_str() == Some("update")),
            "update window must be created on demand so it uses zero idle WebView2 RAM"
        );
        let update_cap: Value =
            serde_json::from_str(include_str!("../capabilities/update.json")).unwrap();
        assert_eq!(update_cap["windows"], json!(["update"]));
        let perms = update_cap["permissions"].as_array().unwrap();
        assert!(perms.iter().any(|v| v.as_str() == Some("core:event:allow-listen")));
        assert!(perms.iter().any(|v| v.as_str() == Some("core:event:allow-unlisten")));
    }

    #[test]
    fn bridge_op_policy_allows_non_restart_ops_during_live_and_guards_destructive_mutations() {
        for op in [
            "screens",
            "apps",
            "memory",
            "notes",
            "speaker",
            "voice_profile",
            "mic_profile",
            "whoami",
            "recharge",
            "asr_model",
            "version_info",
            "update_check",
            "update_download",
            "history",
            "diagnostic_report",
            "feedback_qr",
            "feedback_submit",
            "funnel",
            "ark_status",
            "ark_verify",
            "openai-compatible_status",
            "openai-compatible_verify",
        ] {
            assert!(!is_destructive_brain_mutation(op), "safe op: {op}");
            assert_eq!(check_bridge_op_allowed(op, false, false), Ok(false));
            assert_eq!(check_bridge_op_allowed(op, false, true), Ok(false));
            assert_eq!(check_bridge_op_allowed(op, true, true), Ok(false));
        }

        let blocked = Err("请先停止当前任务");
        for op in [
            "login",
            "logout",
            "update_apply",
            "ark_save",
            "ark_remove",
            "openai_save",
            "openai-compatible_remove",
        ] {
            assert!(is_destructive_brain_mutation(op), "destructive op: {op}");
            assert_eq!(check_bridge_op_allowed(op, false, false), Ok(true));
            assert_eq!(check_bridge_op_allowed(op, false, true), blocked);
            assert_eq!(check_bridge_op_allowed(op, true, false), blocked);
        }
    }

    #[test]
    fn live_text_validation_accepts_up_to_2000_chars() {
        let stream = "12345678-1234-1234-1234-1234567890ab";
        let trimmed = validate_live_text_payload(stream, "  继续执行  ");
        assert_eq!(trimmed.as_deref(), Ok("继续执行"));
        let cjk_500 = "好".repeat(500);
        assert_eq!(validate_live_text_payload(stream, &cjk_500), Ok(cjk_500));
        let cjk_2000 = "长".repeat(2000);
        assert_eq!(validate_live_text_payload(stream, &cjk_2000), Ok(cjk_2000));
        let cjk_2001 = "超".repeat(2001);
        assert_eq!(validate_live_text_payload(stream, &cjk_2001), Err("拒绝请求"));
        assert_eq!(validate_live_text_payload(stream, "   "), Err("拒绝请求"));
        assert_eq!(validate_live_text_payload("short-stream", "你好"), Err("拒绝请求"));
    }

    #[test]
    fn stop_schedules_the_watchdog_even_when_the_writer_holds_the_pipe_lock() {
        let running = Running::default();
        assert!(!running.may_have_child());
        let writer = running.0.lock().unwrap();
        assert_eq!(stop_dispatch_plan(false, running.may_have_child()), (true, true));
        assert_eq!(stop_dispatch_plan(true, running.may_have_child()), (false, true));
        drop(writer);
        assert!(!running.may_have_child());
    }

    #[test]
    fn live_input_and_stop_plan_respect_exclusive_running_jobs() {
        assert_eq!(check_live_input_allowed(true, false), Ok(()));
        assert_eq!(check_live_input_allowed(false, false), Ok(()));
        // Muting (`activate == false`) remains permitted even during an exclusive Running job.
        assert_eq!(check_live_input_allowed(false, true), Ok(()));
        // Unmuting or sending live_text (`activate == true`) is blocked while Running is occupied.
        assert_eq!(check_live_input_allowed(true, true), Err("请先停止当前任务"));

        // stop() runs cancel_local only when no SessionHost run is active, while notify_stop
        // fires whenever SessionHost is inactive OR an exclusive Running bridge child is active.
        assert_eq!(stop_dispatch_plan(false, false), (true, true));
        assert_eq!(stop_dispatch_plan(false, true), (true, true));
        assert_eq!(stop_dispatch_plan(true, false), (false, false));
        assert_eq!(stop_dispatch_plan(true, true), (false, true));
    }

    #[test]
    fn island_placement_anchors_center_top_clamps_on_resize_and_snaps_within_8pt() {
        let area = [0, 0, 1920, 1040];
        let scale = 1.0;

        // 1. Default top-center placement.
        let (dx, dy) = island_frame_for_offset(area, scale, 540, 82, None);
        assert_eq!((dx, dy), (690, 5));

        // 2. Dragged 240pt right and 120pt lower -> persists logical { centerX: 240, topInset: 125 }.
        let off = compute_island_offset(area, scale, dx + 240, dy + 120, 540, 82).expect("custom offset");
        assert_eq!(
            off,
            IslandOffset {
                center_x: 240.0,
                top_inset: 125.0
            }
        );

        // Expanding pill horizontally/vertically keeps horizontal center and top edge anchored.
        let (ex, ey) = island_frame_for_offset(area, scale, 600, 128, Some(off));
        assert_eq!(ex + 300, 960 + 240);
        assert_eq!(ey, 125);

        // Shrinking display / tall menu clamps cleanly inside live work area without losing window.
        let small = [0, 25, 900, 600];
        let (sx, sy) = island_frame_for_offset(small, scale, 540, 520, Some(off));
        assert!(sx >= small[0] && sx + 540 <= small[0] + small[2]);
        assert!(sy >= small[1] && sy + 520 <= small[1] + small[3]);

        // 3. 8pt logical snap-back (including under 1.5x Windows DPI where 8pt == 12 physical px).
        let hi_area = [0, 0, 2880, 1560];
        let hi_scale = 1.5;
        let (hdx, hdy) = island_frame_for_offset(hi_area, hi_scale, 810, 123, None);
        // 8pt logical = 12 physical px -> snaps back to default (None).
        assert_eq!(
            compute_island_offset(hi_area, hi_scale, hdx + 12, hdy + 12, 810, 123),
            None
        );
        // 9pt logical = 14 physical px -> keeps custom offset.
        let kept = compute_island_offset(hi_area, hi_scale, hdx + 14, hdy, 810, 123).expect("outside 8pt");
        assert_eq!(kept.center_x, 9.0);
        assert_eq!(kept.top_inset, DEFAULT_ISLAND_TOP_INSET);

        // 4. Stable display key prioritizes EDID/PnP device ID, then Win32 device name, then geometry.
        assert_eq!(
            normalize_display_key(Some(r"\\?\DISPLAY#DELA0EC#1"), Some(r"\\.\DISPLAY1"), area),
            r"id:\\?\DISPLAY#DELA0EC#1"
        );
        assert_eq!(
            normalize_display_key(Some("  "), Some(r"\\.\DISPLAY2"), area),
            r"dev:\\.\DISPLAY2"
        );
        assert_eq!(normalize_display_key(None, None, area), "area:0:0:1920:1040");

        // 5. JSON round-trip & graceful migration/skip of legacy `[i32; 2]` entries without crashing.
        let mixed = r#"{
            "0:0:1920:1040": [690, 12],
            "id:MON-1": {"centerX": 180, "topInset": 96},
            "dev:\\\\.\\DISPLAY2": {"cx": -40, "top": 20},
            "bad": {"centerX": "nan", "topInset": 10},
            "": {"centerX": 10, "topInset": 10}
        }"#;
        let parsed = parse_island_positions(mixed);
        assert_eq!(parsed.len(), 2);
        assert_eq!(
            parsed.get("id:MON-1"),
            Some(&IslandOffset {
                center_x: 180.0,
                top_inset: 96.0
            })
        );
        assert_eq!(
            parsed.get(r"dev:\\.\DISPLAY2"),
            Some(&IslandOffset {
                center_x: -40.0,
                top_inset: 20.0
            })
        );
        let serialized = serialize_island_positions(&parsed).unwrap();
        assert_eq!(parse_island_positions(&serialized), parsed);
        assert!(parse_island_positions("not-json").is_empty());
        assert!(parse_island_positions("[]").is_empty());

        // 6. Active monitor selection skips inactive ghost entries at iDevNum=0 and picks DISPLAY_DEVICE_ACTIVE.
        assert_eq!(
            select_active_monitor_device_id(&[
                (0, r"\\?\DISPLAY#GHOST#0".into()),
                (DISPLAY_DEVICE_ACTIVE, r"\\?\DISPLAY#DELA0EC#1".into()),
            ]),
            Some(r"\\?\DISPLAY#DELA0EC#1".into())
        );
        assert_eq!(
            select_active_monitor_device_id(&[(0, r"\\?\DISPLAY#FALLBACK#0".into())]),
            Some(r"\\?\DISPLAY#FALLBACK#0".into())
        );
        assert_eq!(select_active_monitor_device_id(&[(0, "   ".into())]), None);
    }
}
