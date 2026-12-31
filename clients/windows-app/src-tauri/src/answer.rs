//! The island owns the session. This non-activating window only presents its current card.
use serde_json::{Value, json};
use std::sync::Mutex;
use tauri::{AppHandle, Emitter, Manager, WebviewWindow};

#[derive(Default)]
pub struct Answer(Mutex<Option<Value>>);

fn rect(window: &WebviewWindow) -> Option<[i32; 4]> {
    let pos = window.outer_position().ok()?;
    let size = window.outer_size().ok()?;
    Some([pos.x, pos.y, size.width as i32, size.height as i32])
}

fn place(area: [i32; 4], pill: [i32; 4], size: [i32; 2], scale: f64) -> [i32; 4] {
    let [left, top, w, h] = area;
    let px = |v: i32| (f64::from(v) * scale).round() as i32;
    let width = px(size[0]).min(w);
    let height = px(size[1]).min(h);
    let x = (left + w - width - px(16)).max(left);
    let mut y = top + px(14);
    let [a, b, c, d] = pill;
    if x < a + c + px(12) && x + width > a - px(12) && y < b + d + px(12) && y + height > b - px(12) {
        y = b + d + px(12);
    }
    [x, y.clamp(top, top + h - height), width, height]
}

/// Compute a collision-free position for a visible pinned widget that overlaps
/// the corner answer card. Returns `None` when the rectangles do not intersect.
pub fn avoid_answer(widget: [i32; 4], answer: [i32; 4], bounds: [i32; 4], scale: f64) -> Option<[i32; 2]> {
    let [a, b, c, d] = widget;
    let [x, y, w, h] = answer;
    if !(a < x + w && a + c > x && b < y + h && b + d > y) {
        return None;
    }
    let gap = (12.0 * scale).round() as i32;
    let [left, top, bw, bh] = bounds;
    let max_x = left + (bw - c).max(0);
    let max_y = top + (bh - d).max(0);
    let (wx, wy) = if y + h + gap + d <= top + bh {
        (a.clamp(left, max_x), (y + h + gap).clamp(top, max_y))
    } else {
        ((x - gap - c).clamp(left, max_x), b.clamp(top, max_y))
    };
    Some([wx, wy])
}

pub fn position(app: &AppHandle) -> Result<(), String> {
    let answer = app.get_webview_window("answer").ok_or("missing answer window")?;
    let island = app.get_webview_window("island").ok_or("missing island")?;
    let monitor = island
        .current_monitor()
        .ok()
        .flatten()
        .or_else(|| island.primary_monitor().ok().flatten())
        .ok_or("missing display")?;
    let area = monitor.work_area();
    let bounds = [
        area.position.x,
        area.position.y,
        area.size.width as i32,
        area.size.height as i32,
    ];
    let scale = monitor.scale_factor();
    let dims = {
        let state = app.state::<Answer>();
        let current = state.0.lock().map_err(|_| "answer unavailable")?;
        let Some(card) = current.as_ref() else { return Ok(()) };
        let Some(height) = parse_layout_height(card.get("height")) else {
            return Ok(());
        };
        let width = match card["kind"].as_str() {
            Some("surface") => 486,
            Some("problem") => 456,
            _ => 380,
        };
        [width, height as i32]
    };
    let frame = rect(&island).ok_or("island bounds")?;
    let pill = app.state::<crate::island::HitArea>().pill_rect(frame);
    let [x, y, w, h] = place(bounds, pill, dims, scale);
    crate::island::set_bounds_no_activate(&answer, x, y, w, h)?;
    // A pinned widget may already have been dragged away from the corner.
    if let Some(widget) = app.get_webview_window("pinned")
        && crate::island::is_hwnd_visible(&widget)
        && let Some(wrect) = rect(&widget)
        && let Some([wx, wy]) = avoid_answer(wrect, [x, y, w, h], bounds, scale)
    {
        crate::set_pinned_pos_programmatic(&widget, wx, wy);
    }
    Ok(())
}

pub fn clear_and_hide(app: &AppHandle) {
    if let Ok(mut guard) = app.state::<Answer>().0.lock() {
        *guard = None;
    }
    freefall_windows::win::monitor::set_answer_window(0);
    if let Some(answer) = app.get_webview_window("answer") {
        let _ = crate::island::set_click_through(&answer, true);
        crate::island::hide_no_activate(&answer);
    }
    crate::reposition_pinned_default(app);
    let _ = app.emit_to("answer", "answer_changed", ());
}

fn parse_layout_height(data: Option<&Value>) -> Option<u64> {
    let val = data?;
    let raw = val.as_u64().or_else(|| {
        val.as_f64()
            .filter(|f| f.is_finite() && *f > 0.0)
            .map(|f| f.round() as u64)
    })?;
    Some(raw.clamp(100, 340))
}

fn default_card_height(card: &Value) -> u64 {
    match card["kind"].as_str() {
        Some("surface") => 172,
        Some("problem") => 144,
        Some("approval") => 128,
        _ => 140,
    }
}

fn normalize_card_height(card: &mut Value) {
    let height = parse_layout_height(card.get("height")).unwrap_or_else(|| default_card_height(card));
    card["height"] = json!(height);
}

#[tauri::command]
pub fn answer_available(app: AppHandle, window: WebviewWindow) -> bool {
    let ok = window.label() == "island" && app.get_webview_window("answer").is_some();
    crate::log_bridge_note("INFO", "answer_avail", Some(window.label()), None, Some(i64::from(ok)));
    ok
}

#[tauri::command]
pub fn answer_publish(app: AppHandle, window: WebviewWindow, mut card: Option<Value>) -> Result<(), String> {
    let card_kind = card
        .as_ref()
        .and_then(|obj| obj["kind"].as_str())
        .unwrap_or("none")
        .to_string();
    crate::log_bridge_note(
        "INFO",
        "answer_publish_enter",
        Some(&card_kind),
        None,
        Some(i64::from(card.is_some())),
    );
    if window.label() != "island" {
        return Err("拒绝请求".into());
    }
    if let Some(ref obj) = card
        && !obj.is_object()
    {
        return Err("拒绝请求".into());
    }
    if crate::is_shutting_down() {
        return Ok(());
    }
    let answer = app.get_webview_window("answer").ok_or("missing answer")?;
    let state = app.state::<Answer>();
    let hide = card.is_none();
    if !hide && !crate::island::is_hwnd_visible(&window) {
        crate::wake_island_no_activate(&app, true);
    }
    if let Some(ref mut obj) = card {
        normalize_card_height(obj);
    }
    *state.0.lock().map_err(|_| "answer unavailable")? = card;
    if hide {
        freefall_windows::win::monitor::set_answer_window(0);
        let _ = crate::island::set_click_through(&answer, true);
        crate::island::hide_no_activate(&answer);
        crate::reposition_pinned_default(&app);
        crate::log_bridge_note("INFO", "answer_publish_hide", None, None, None);
    } else {
        if let Ok(raw) = answer.hwnd() {
            freefall_windows::win::monitor::set_answer_window(raw.0 as isize);
        }
        // Pre-position via pure Win32 SetWindowPos before showing so the corner card
        // never flashes at (0, 0) and tao never queues an async ShowWindow(SW_HIDE).
        if position(&app).is_err() {
            crate::log_bridge_note("WARNING", "answer_position_failed", Some(&card_kind), None, None);
        }
        let was_visible = crate::island::is_hwnd_visible(&answer);
        if !was_visible {
            // Don't take clicks until measured layout completes, using direct Win32
            // click-through so tao never runs ShowWindow(SW_HIDE) on WindowFlags::VISIBLE=false.
            let _ = crate::island::set_click_through(&answer, true);
        }
        crate::island::show_no_activate(&answer)?;
        let visible_flag = i64::from(crate::island::is_hwnd_visible(&answer));
        crate::log_bridge_note(
            "INFO",
            "answer_publish_show",
            Some(&card_kind),
            None,
            Some(visible_flag),
        );
    }
    app.emit_to("answer", "answer_changed", ()).map_err(|e| e.to_string())
}

#[tauri::command]
pub fn answer_current(app: AppHandle, window: WebviewWindow) -> Result<Option<Value>, String> {
    if window.label() != "answer" {
        return Err("拒绝请求".into());
    }
    if crate::is_shutting_down() {
        return Ok(None);
    }
    let state = app.state::<Answer>();
    Ok(state.0.lock().map_err(|_| "answer unavailable")?.clone())
}

#[tauri::command]
pub fn answer_event(
    app: AppHandle,
    window: WebviewWindow,
    id: String,
    action: String,
    data: Option<Value>,
) -> Result<(), String> {
    crate::log_bridge_note("INFO", "answer_event_enter", Some(&action), None, None);
    if window.label() != "answer" {
        return Err("拒绝请求".into());
    }
    if crate::is_shutting_down() {
        return Ok(());
    }
    let state = app.state::<Answer>();
    let mut current = state.0.lock().map_err(|_| "answer unavailable")?;
    let card = current.as_mut().filter(|v| v["id"] == id).ok_or("expired answer")?;
    match action.as_str() {
        "layout" => {
            let height = parse_layout_height(data.as_ref()).ok_or("invalid size")?;
            card["height"] = json!(height);
            drop(current);
            position(&app)?;
            crate::island::set_click_through(&window, false)?;
            if !crate::island::is_hwnd_visible(&window) {
                let _ = crate::island::show_no_activate(&window);
            }
            crate::log_bridge_note("INFO", "answer_layout_ok", None, None, Some(height as i64));
            Ok(())
        }
        "copy" if card["kind"] == "reply" => copy_text(&window, card["text"].as_str().unwrap_or_default().trim()),
        "decline" if card["kind"] == "approval" => {
            drop(current);
            app.emit_to("island", "answer_action", json!({"id":id,"action":action,"data":data}))
                .map_err(|e| e.to_string())
        }
        "login" | "cancel-login" | "refresh-account" | "reconnect" | "retry" | "account-settings"
        | "privacy-settings"
            if card["kind"] == "problem" =>
        {
            drop(current);
            app.emit_to("island", "answer_action", json!({"id":id,"action":action,"data":data}))
                .map_err(|e| e.to_string())
        }
        "dismiss" | "choose" | "settings" | "feedback" | "visible" | "surface"
            if card["kind"] != "approval" || action == "visible" =>
        {
            drop(current);
            if action == "visible" {
                let _ = crate::island::set_click_through(&window, false);
            }
            app.emit_to("island", "answer_action", json!({"id":id,"action":action,"data":data}))
                .map_err(|e| e.to_string())
        }
        _ => Err("拒绝请求".into()),
    }
}

// A surface button is resolved by the session owner, not by the reading window.
#[tauri::command]
pub fn answer_copy_value(app: AppHandle, window: WebviewWindow, id: String, text: String) -> Result<(), String> {
    if window.label() != "island" || text.len() > 65536 {
        return Err("拒绝请求".into());
    }
    let state = app.state::<Answer>();
    let current = state.0.lock().map_err(|_| "answer unavailable")?;
    if !current
        .as_ref()
        .is_some_and(|v| v["id"] == id && v["kind"] == "surface")
    {
        return Err("expired answer".into());
    }
    drop(current);
    copy_text(&window, &text)
}

// WebView2's Clipboard API requires focus, which a reading panel must never steal.
pub(crate) fn copy_text(window: &WebviewWindow, text: &str) -> Result<(), String> {
    use windows::Win32::{
        Foundation::{GlobalFree, HANDLE, HWND},
        System::{
            DataExchange::{CloseClipboard, EmptyClipboard, OpenClipboard, SetClipboardData},
            Memory::{GMEM_MOVEABLE, GlobalAlloc, GlobalLock, GlobalUnlock},
            Ole::CF_UNICODETEXT,
        },
    };
    let owner = HWND(window.hwnd().map_err(|e| e.to_string())?.0 as _);
    let units: Vec<_> = text.encode_utf16().chain([0]).collect();
    // SAFETY: allocate exactly the NUL-terminated UTF-16 buffer. Ownership transfers
    // to Windows on success only. Close every clipboard opened by this call.
    unsafe {
        let mem = GlobalAlloc(GMEM_MOVEABLE, units.len() * 2).map_err(|e| e.to_string())?;
        let ptr = GlobalLock(mem);
        if !ptr.is_null() {
            std::ptr::copy_nonoverlapping(units.as_ptr(), ptr.cast(), units.len());
            let _ = GlobalUnlock(mem);
            if OpenClipboard(Some(owner)).is_ok() {
                let ok =
                    EmptyClipboard().is_ok() && SetClipboardData(CF_UNICODETEXT.0 as u32, Some(HANDLE(mem.0))).is_ok();
                let _ = CloseClipboard();
                if ok {
                    return Ok(());
                }
            }
        }
        let _ = GlobalFree(Some(mem));
    }
    Err("剪贴板不可用".into())
}

#[cfg(test)]
mod tests {
    use super::{avoid_answer, default_card_height, normalize_card_height, parse_layout_height, place};
    use serde_json::json;

    #[test]
    fn normalize_card_height_clamps_and_converts_fractional_dpi_floats() {
        let mut float_card = json!({"kind": "reply", "height": 180.6});
        normalize_card_height(&mut float_card);
        assert_eq!(float_card["height"].as_u64(), Some(181));

        let mut tiny_card = json!({"kind": "reply", "height": 40});
        normalize_card_height(&mut tiny_card);
        assert_eq!(tiny_card["height"].as_u64(), Some(100));

        let mut huge_card = json!({"kind": "surface", "height": 999});
        normalize_card_height(&mut huge_card);
        assert_eq!(huge_card["height"].as_u64(), Some(340));

        let mut missing_card = json!({"kind": "approval"});
        normalize_card_height(&mut missing_card);
        assert_eq!(missing_card["height"].as_u64(), Some(128));
    }

    #[test]
    fn layout_height_accepts_integer_and_fractional_dpi_floats() {
        assert_eq!(parse_layout_height(Some(&json!(180))), Some(180));
        assert_eq!(parse_layout_height(Some(&json!(180.4))), Some(180));
        assert_eq!(parse_layout_height(Some(&json!(180.6))), Some(181));
        assert_eq!(parse_layout_height(Some(&json!(40.0))), Some(100));
        assert_eq!(parse_layout_height(Some(&json!(999.9))), Some(340));
        assert_eq!(parse_layout_height(Some(&json!(-5.0))), None);
        assert_eq!(parse_layout_height(Some(&json!("180"))), None);
        assert_eq!(parse_layout_height(None), None);
        assert_eq!(default_card_height(&json!({"kind":"surface"})), 172);
        assert_eq!(default_card_height(&json!({"kind":"problem"})), 144);
        assert_eq!(default_card_height(&json!({"kind":"approval"})), 128);
        assert_eq!(default_card_height(&json!({"kind":"reply"})), 140);
    }

    #[test]
    fn corner_respects_work_area_scale_and_island() {
        assert_eq!(
            place([0, 0, 1920, 1040], [690, 12, 540, 82], [380, 116], 1.),
            [1524, 14, 380, 116]
        );
        assert_eq!(
            place([-1280, 40, 1280, 720], [-800, 52, 675, 103], [380, 200], 1.25),
            [-495, 170, 475, 250]
        );
        assert_eq!(
            place([0, 0, 320, 200], [0, 0, 300, 64], [380, 268], 1.),
            [0, 0, 320, 200]
        );
    }

    #[test]
    fn pinned_widget_avoids_overlapping_answer_card() {
        // Non-overlapping widget dragged to bottom-left stays untouched.
        assert_eq!(
            avoid_answer([40, 600, 320, 160], [1524, 14, 380, 180], [0, 0, 1920, 1040], 1.0),
            None
        );
        // Top-right widget overlapping answer moves cleanly below with 12px scaled gap.
        assert_eq!(
            avoid_answer([1584, 14, 320, 160], [1524, 14, 380, 180], [0, 0, 1920, 1040], 1.0),
            Some([1584, 206])
        );
        // Short display where below overflows falls back to the left of answer.
        assert_eq!(
            avoid_answer([1584, 14, 320, 200], [1524, 14, 380, 240], [0, 0, 1920, 420], 1.0),
            Some([1192, 14])
        );
        // Secondary negative-origin monitor with 1.25x DPI scaling.
        assert_eq!(
            avoid_answer([-420, 54, 400, 150], [-495, 54, 475, 200], [-1280, 40, 1280, 720], 1.25),
            Some([-420, 269])
        );
    }
}
