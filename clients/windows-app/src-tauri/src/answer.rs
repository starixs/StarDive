//! The island owns the session. This non-activating window only presents its current card.
use serde_json::{Value, json};
use std::sync::Mutex;
use tauri::{AppHandle, Emitter, Manager, PhysicalPosition, PhysicalSize, WebviewWindow};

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
        let Some(height) = card["height"].as_u64() else {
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
    answer
        .set_position(PhysicalPosition::new(x, y))
        .map_err(|e| e.to_string())?;
    answer
        .set_size(PhysicalSize::new(w as u32, h as u32))
        .map_err(|e| e.to_string())?;
    // A pinned widget may already have been dragged away from the corner.
    if let Some(widget) = app.get_webview_window("pinned")
        && widget.is_visible().unwrap_or(false)
        && let Some([a, b, c, d]) = rect(&widget)
        && a < x + w
        && a + c > x
        && b < y + h
        && b + d > y
    {
        let gap = (12.0 * scale).round() as i32;
        let (wx, wy) = if y + h + gap + d <= bounds[1] + bounds[3] {
            (a, y + h + gap)
        } else {
            ((x - gap - c).max(bounds[0]), b)
        };
        let _ = widget.set_position(PhysicalPosition::new(wx, wy));
    }
    Ok(())
}

#[tauri::command]
pub fn answer_available(window: WebviewWindow) -> bool {
    window.label() == "island" && window.get_webview_window("answer").is_some()
}

#[tauri::command]
pub fn answer_publish(app: AppHandle, window: WebviewWindow, card: Option<Value>) -> Result<(), String> {
    if window.label() != "island" {
        return Err("拒绝请求".into());
    }
    let answer = app.get_webview_window("answer").ok_or("missing answer")?;
    let state = app.state::<Answer>();
    let hide = card.is_none();
    if !hide && !window.is_visible().unwrap_or(false) {
        let _ = crate::island::show_no_activate(&window);
    }
    *state.0.lock().map_err(|_| "answer unavailable")? = card;
    if hide {
        freefall_windows::win::monitor::set_answer_window(0);
        let _ = answer.hide();
    } else {
        if let Ok(raw) = answer.hwnd() {
            freefall_windows::win::monitor::set_answer_window(raw.0 as isize);
        }
        if !answer.is_visible().unwrap_or(false) {
            // WebView2 may suspend scripts in hidden windows. Wake the transparent
            // view before dispatch, but don't take focus or clicks while measuring.
            let _ = answer.set_ignore_cursor_events(true);
            crate::island::show_no_activate(&answer)?;
        }
    }
    app.emit_to("answer", "answer_changed", ()).map_err(|e| e.to_string())
}

#[tauri::command]
pub fn answer_current(app: AppHandle, window: WebviewWindow) -> Result<Option<Value>, String> {
    if window.label() != "answer" {
        return Err("拒绝请求".into());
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
    if window.label() != "answer" {
        return Err("拒绝请求".into());
    }
    let state = app.state::<Answer>();
    let mut current = state.0.lock().map_err(|_| "answer unavailable")?;
    let card = current.as_mut().filter(|v| v["id"] == id).ok_or("expired answer")?;
    match action.as_str() {
        "layout" => {
            let height = data.as_ref().and_then(Value::as_u64).ok_or("invalid size")?;
            card["height"] = json!(height.clamp(100, 340));
            drop(current);
            position(&app)?;
            window.set_ignore_cursor_events(false).map_err(|e| e.to_string())
        }
        "copy" if card["kind"] == "reply" => copy_text(&window, card["text"].as_str().unwrap_or_default().trim()),
        "dismiss" | "choose" | "settings" | "feedback" | "visible" | "surface"
            if card["kind"] != "approval" || action == "visible" =>
        {
            drop(current);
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
fn copy_text(window: &WebviewWindow, text: &str) -> Result<(), String> {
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
    use super::place;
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
}
