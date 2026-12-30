//! X11 backends (Linux only): single-screen full-screen capture from the root
//! window, XTest input for drive mode, and the XInput2 monitor.
//!
//! Never run on real Linux by its author: built and cross-checked from macOS
//! (`cargo check --target x86_64-unknown-linux-gnu`); the Xvfb end-to-end test
//! (`clients/linux/scripts/e2e.sh`) exercises it on a Linux runner.

use std::collections::HashSet;
use std::sync::mpsc::Sender;
use std::time::Instant;

use freefall_client_core::backend::{Capture, Frame, Input};
use freefall_client_core::plan::{Held, PlannedEvent};
use freefall_client_core::privacy::{CapturePlan, TargetBinding, point_in_bounds};
use freefall_client_core::protocol::{DisplayInfo, Mode, Point};
use x11rb::connection::{Connection, RequestConnection};
use x11rb::protocol::Event;
use x11rb::protocol::randr::ConnectionExt as _;
use x11rb::protocol::xinput::{self, ConnectionExt as _};
use x11rb::protocol::xproto::{self, AtomEnum, ConnectionExt as _, ImageFormat, ImageOrder, MapState, Window};
use x11rb::protocol::xtest::ConnectionExt as _;
use x11rb::rust_connection::RustConnection;
use x11rb::wrapper::ConnectionExt as _;

use crate::input::{self, Op};
use crate::keysyms;
use crate::monitor;
use crate::pixels::{self, Canvas, PixelFormat};
use crate::windows::X11Window;

fn e<E: std::fmt::Display>(err: E) -> String {
    format!("x11: {err}")
}

struct Atoms {
    client_list_stacking: u32,
    client_list: u32,
    wm_pid: u32,
    wm_state: u32,
    wm_state_hidden: u32,
}

/// One X connection with what every backend needs from it.
pub struct X11 {
    conn: RustConnection,
    screen: usize,
    root: Window,
    atoms: Atoms,
}

impl X11 {
    pub fn connect() -> Result<X11, String> {
        let (conn, screen) = RustConnection::connect(None).map_err(e)?;
        let root = conn.setup().roots[screen].root;
        let atom = |name: &[u8]| -> Result<u32, String> {
            Ok(conn.intern_atom(false, name).map_err(e)?.reply().map_err(e)?.atom)
        };
        let atoms = Atoms {
            client_list_stacking: atom(b"_NET_CLIENT_LIST_STACKING")?,
            client_list: atom(b"_NET_CLIENT_LIST")?,
            wm_pid: atom(b"_NET_WM_PID")?,
            wm_state: atom(b"_NET_WM_STATE")?,
            wm_state_hidden: atom(b"_NET_WM_STATE_HIDDEN")?,
        };
        Ok(X11 {
            conn,
            screen,
            root,
            atoms,
        })
    }

    fn prop32(&self, w: Window, prop: u32, kind: impl Into<u32>, max: u32) -> Vec<u32> {
        self.conn
            .get_property(false, w, prop, kind.into(), 0, max)
            .ok()
            .and_then(|c| c.reply().ok())
            .and_then(|r| r.value32().map(|v| v.collect()))
            .unwrap_or_default()
    }

    /// Top-level ancestor (child of the root) of `w`.
    fn frame_of(&self, mut w: Window) -> Option<Window> {
        for _ in 0..32 {
            let tree = self.conn.query_tree(w).ok()?.reply().ok()?;
            if tree.parent == self.root || tree.parent == x11rb::NONE {
                return Some(w);
            }
            w = tree.parent;
        }
        None
    }

    fn describe(&self, id: Window) -> Option<X11Window> {
        let attrs = self.conn.get_window_attributes(id).ok()?.reply().ok()?;
        let geo = self.conn.get_geometry(id).ok()?.reply().ok()?;
        let at = self
            .conn
            .translate_coordinates(id, self.root, 0, 0)
            .ok()?
            .reply()
            .ok()?;
        let frame = self.frame_of(id)?;
        let offset = if frame == id {
            [0, 0]
        } else {
            let o = self.conn.translate_coordinates(id, frame, 0, 0).ok()?.reply().ok()?;
            [o.dst_x as i32, o.dst_y as i32]
        };
        let pid = self
            .prop32(id, self.atoms.wm_pid, AtomEnum::CARDINAL, 1)
            .first()
            .copied();
        let hidden = self
            .prop32(id, self.atoms.wm_state, AtomEnum::ATOM, 64)
            .contains(&self.atoms.wm_state_hidden);
        Some(X11Window {
            id,
            frame,
            pid,
            rect: [at.dst_x as i32, at.dst_y as i32, geo.width as i32, geo.height as i32],
            offset,
            viewable: attrs.map_state == MapState::VIEWABLE,
            hidden,
        })
    }

    /// Managed windows bottom to top (`_NET_CLIENT_LIST_STACKING`, else
    /// `_NET_CLIENT_LIST`), plus override-redirect top-levels (menus,
    /// tooltips) that carry a pid. Without a window manager: the root's
    /// mapped children that carry a pid.
    pub fn list(&self) -> Vec<X11Window> {
        let mut ids = self.prop32(self.root, self.atoms.client_list_stacking, AtomEnum::WINDOW, 4096);
        if ids.is_empty() {
            ids = self.prop32(self.root, self.atoms.client_list, AtomEnum::WINDOW, 4096);
        }
        let managed = !ids.is_empty();
        let children = self
            .conn
            .query_tree(self.root)
            .ok()
            .and_then(|c| c.reply().ok())
            .map(|t| t.children)
            .unwrap_or_default();
        let mut seen: HashSet<Window> = ids.iter().copied().collect();
        for c in children {
            if seen.contains(&c) {
                continue;
            }
            let extra = if managed {
                self.conn
                    .get_window_attributes(c)
                    .ok()
                    .and_then(|a| a.reply().ok())
                    .is_some_and(|a| a.override_redirect)
            } else {
                true
            };
            if extra {
                ids.push(c);
                seen.insert(c);
            }
        }
        ids.into_iter()
            .filter_map(|id| self.describe(id))
            .filter(|w| w.pid.is_some())
            .collect()
    }

    /// Monitors from RandR, primary first; the whole screen without RandR.
    pub fn monitors(&self) -> Vec<[f64; 4]> {
        let mut out: Vec<(bool, [f64; 4])> = self
            .conn
            .randr_get_monitors(self.root, true)
            .ok()
            .and_then(|c| c.reply().ok())
            .map(|r| {
                r.monitors
                    .iter()
                    .map(|m| (m.primary, [m.x as f64, m.y as f64, m.width as f64, m.height as f64]))
                    .collect()
            })
            .unwrap_or_default();
        out.sort_by_key(|(primary, _)| !*primary);
        if out.is_empty() {
            let s = &self.conn.setup().roots[self.screen];
            out.push((true, [0.0, 0.0, s.width_in_pixels as f64, s.height_in_pixels as f64]));
        }
        out.into_iter().map(|(_, r)| r).collect()
    }

    fn format(&self, depth: u8, visual: u32) -> Result<PixelFormat, String> {
        let setup = self.conn.setup();
        let pf = setup
            .pixmap_formats
            .iter()
            .find(|f| f.depth == depth)
            .ok_or("no pixmap format for the depth")?;
        let v = setup
            .roots
            .iter()
            .flat_map(|s| s.allowed_depths.iter())
            .flat_map(|d| d.visuals.iter())
            .find(|v| v.visual_id == visual)
            .ok_or("unknown visual")?;
        Ok(PixelFormat {
            bits_per_pixel: pf.bits_per_pixel,
            red_mask: v.red_mask,
            green_mask: v.green_mask,
            blue_mask: v.blue_mask,
            lsb_first: setup.image_byte_order == ImageOrder::LSB_FIRST,
        })
    }

    fn scanline_pad(&self, depth: u8) -> u8 {
        self.conn
            .setup()
            .pixmap_formats
            .iter()
            .find(|f| f.depth == depth)
            .map(|f| f.scanline_pad)
            .unwrap_or(32)
    }

    /// One rectangle of a drawable as RGB.
    fn image(&self, drawable: u32, visual: u32, x: i16, y: i16, w: u16, h: u16) -> Result<Vec<u8>, String> {
        let r = self
            .conn
            .get_image(ImageFormat::Z_PIXMAP, drawable, x, y, w, h, !0)
            .map_err(e)?
            .reply()
            .map_err(e)?;
        let visual = if r.visual != x11rb::NONE { r.visual } else { visual };
        let f = self.format(r.depth, visual)?;
        let stride = pixels::x11_stride(w as u32, f.bits_per_pixel, self.scanline_pad(r.depth));
        pixels::to_rgb(&r.data, w as u32, h as u32, stride, f)
    }

    fn keyboard_map(&self) -> Result<(u8, u8, Vec<u32>), String> {
        let s = self.conn.setup();
        let (min, max) = (s.min_keycode, s.max_keycode);
        let r = self
            .conn
            .get_keyboard_mapping(min, max - min + 1)
            .map_err(e)?
            .reply()
            .map_err(e)?;
        Ok((min, r.keysyms_per_keycode, r.keysyms))
    }

    fn keycodes_in_map(min: u8, per: u8, syms: &[u32], keysym: u32) -> Vec<(u8, bool)> {
        let per = per.max(1) as usize;
        let mut out = Vec::new();
        for (i, chunk) in syms.chunks(per).enumerate() {
            if chunk.first() == Some(&keysym) {
                out.push((min + i as u8, false));
            } else if chunk.get(1) == Some(&keysym) {
                out.push((min + i as u8, true));
            }
        }
        out
    }

    /// Keycodes whose first two columns hold `keysym`, with whether Shift is needed.
    fn keycodes_for(&self, keysym: u32) -> Result<Vec<(u8, bool)>, String> {
        let (min, per, syms) = self.keyboard_map()?;
        Ok(Self::keycodes_in_map(min, per, &syms, keysym))
    }

    /// The pointer position in root coordinates.
    pub fn pointer(&self) -> Result<(i16, i16), String> {
        let p = self.conn.query_pointer(self.root).map_err(e)?.reply().map_err(e)?;
        Ok((p.root_x, p.root_y))
    }

    /// True iff keyboard focus is safe to deliver onto `shared`:
    /// - Single-monitor X11 desktop always allows keyboard input.
    /// - Multi-monitor: requires the focused window (or pointer for `PointerRoot`)
    ///   to lie inside `shared`, failing closed when focus is on an unshared monitor.
    fn focused_window_on_display(&self, shared: [f64; 4]) -> bool {
        let monitors = self.monitors();
        if monitors.as_slice() == [shared] {
            return true;
        }
        if !monitors.contains(&shared) {
            return false;
        }
        let Some(focus) = self
            .conn
            .get_input_focus()
            .ok()
            .and_then(|c| c.reply().ok())
            .map(|r| r.focus)
        else {
            return false;
        };
        if focus == x11rb::NONE || focus == self.root {
            return false;
        }
        // X11 PointerRoot (1): keyboard follows the pointer.
        if focus == 1 {
            return self.pointer().ok().is_some_and(|(x, y)| {
                point_in_bounds(
                    Point {
                        x: x as f64,
                        y: y as f64,
                    },
                    shared,
                )
            });
        }
        let target_win = self.frame_of(focus).unwrap_or(focus);
        let Some(geo) = self.conn.get_geometry(target_win).ok().and_then(|c| c.reply().ok()) else {
            return false;
        };
        let Some(pos) = self
            .conn
            .translate_coordinates(target_win, self.root, 0, 0)
            .ok()
            .and_then(|c| c.reply().ok())
        else {
            return false;
        };
        let cx = pos.dst_x as f64 + (geo.width as f64 / 2.0);
        let cy = pos.dst_y as f64 + (geo.height as f64 / 2.0);
        point_in_bounds(Point { x: cx, y: cy }, shared)
    }
}

// ------------------------------------------------------------------ capture

pub struct X11Capture {
    x: X11,
    pinned: Option<(u32, [f64; 4])>,
}

impl X11Capture {
    pub fn new(x: X11) -> X11Capture {
        let pinned = x.monitors().first().copied().map(|bounds| (1, bounds));
        X11Capture { x, pinned }
    }

    pub fn selected_bounds(&self) -> Option<[f64; 4]> {
        self.pinned.map(|(_, bounds)| bounds)
    }

    fn full(&self, plan: &CapturePlan) -> Result<Canvas, String> {
        let [x, y, w, h] = plan.region.map(|v| v.round() as i64);
        let root_visual = self.x.conn.setup().roots[self.x.screen].root_visual;
        let rgb = self
            .x
            .image(self.x.root, root_visual, x as i16, y as i16, w as u16, h as u16)?;
        Ok(Canvas {
            width: w as u32,
            height: h as u32,
            rgb,
        })
    }

    /// The frame before scaling and JPEG.
    pub fn grab_canvas(&mut self, display: u32, plan: &CapturePlan) -> Result<Canvas, String> {
        self.verify_display()?;
        if let Some((pinned_id, _)) = self.pinned
            && display != pinned_id
        {
            return Err("capture: display outside shared scope".into());
        }
        let bounds = self.display_bounds(display).ok_or("unknown display")?;
        if !plan.region.iter().all(|v| v.is_finite())
            || plan.region[2] <= 0.0
            || plan.region[3] <= 0.0
            || plan.region[0] < bounds[0]
            || plan.region[1] < bounds[1]
            || plan.region[0] + plan.region[2] > bounds[0] + bounds[2]
            || plan.region[1] + plan.region[3] > bounds[1] + bounds[3]
        {
            return Err("capture: region outside shared display".into());
        }
        self.full(plan)
    }
}

impl Capture for X11Capture {
    fn selected_display(&self) -> Option<u32> {
        self.pinned.map(|(id, _)| id)
    }

    fn verify_display(&self) -> Result<(), String> {
        if let Some((id, expected)) = self.pinned
            && self.display_bounds(id) != Some(expected)
        {
            return Err("display_changed".into());
        }
        Ok(())
    }

    fn displays(&self) -> Vec<DisplayInfo> {
        self.x
            .monitors()
            .iter()
            .enumerate()
            .map(|(i, m)| DisplayInfo {
                id: i as u32 + 1,
                width_pt: m[2],
                height_pt: m[3],
                scale: 1.0,
                origin: [m[0], m[1]],
            })
            .collect()
    }

    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        self.x.monitors().get(display.checked_sub(1)? as usize).copied()
    }

    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        let canvas = self.grab_canvas(display, plan)?;
        let canvas = canvas.fit_width(pixels::frame_width());
        Ok(Frame {
            jpeg: canvas.jpeg(pixels::JPEG_QUALITY)?,
            width: canvas.width,
            height: canvas.height,
        })
    }
}

// ------------------------------------------------------------------ drive-mode input

/// XTest input for drive mode only: it moves the user's pointer and goes to
/// the focused window. Refuses while the user holds a modifier (excluding
/// modifiers the agent itself holds), tracks held keys/buttons for cleanup,
/// and strictly isolates pointer and keyboard input to the shared display.
pub struct XTestInput {
    x: X11,
    shared_bounds: Option<[f64; 4]>,
    held: Held,
}

impl XTestInput {
    pub fn new(x: X11) -> Result<XTestInput, String> {
        let shared_bounds = x.monitors().first().copied();
        Self::with_bounds(x, shared_bounds)
    }

    pub fn with_bounds(x: X11, shared_bounds: Option<[f64; 4]>) -> Result<XTestInput, String> {
        x.conn
            .extension_information(x11rb::protocol::xtest::X11_EXTENSION_NAME)
            .map_err(e)?
            .ok_or("the X server lacks XTest")?;
        Ok(XTestInput {
            x,
            shared_bounds,
            held: Held::default(),
        })
    }

    fn user_holds_modifier(&self) -> Result<bool, String> {
        let keys = self.x.conn.query_keymap().map_err(e)?.reply().map_err(e)?.keys;
        let (min, per, syms) = self.x.keyboard_map()?;
        keysyms::other_modifier_held(&self.held, |sym| {
            for (code, _) in X11::keycodes_in_map(min, per, &syms, sym) {
                if keys[(code / 8) as usize] & (1 << (code % 8)) != 0 {
                    return Ok(true);
                }
            }
            Ok(false)
        })
    }

    fn fake(&self, kind: u8, detail: u8, x: i16, y: i16) -> Result<(), String> {
        self.x
            .conn
            .xtest_fake_input(kind, detail, 0, self.x.root, x, y, 0)
            .map_err(e)?;
        Ok(())
    }

    fn key(&self, keysym: u32, press: bool) -> Result<(), String> {
        let kind = if press {
            xproto::KEY_PRESS_EVENT
        } else {
            xproto::KEY_RELEASE_EVENT
        };
        if let Some((code, shift)) = self.x.keycodes_for(keysym)?.into_iter().min_by_key(|(_, s)| *s) {
            let shift_code = if shift {
                self.x.keycodes_for(0xffe1)?.first().map(|(c, _)| *c)
            } else {
                None
            };
            if let (Some(s), true) = (shift_code, press) {
                self.fake(xproto::KEY_PRESS_EVENT, s, 0, 0)?;
            }
            self.fake(kind, code, 0, 0)?;
            if let (Some(s), false) = (shift_code, press) {
                self.fake(xproto::KEY_RELEASE_EVENT, s, 0, 0)?;
            }
            return Ok(());
        }
        // Not on the keyboard: borrow an unused keycode for this keysym, as
        // xdotool does, and give it back after the release.
        let (min, per, syms) = self.x.keyboard_map()?;
        let per_n = per.max(1) as usize;
        let spare = syms
            .chunks(per_n)
            .enumerate()
            .rev()
            .find(|(_, c)| c.iter().all(|s| *s == 0))
            .map(|(i, _)| min + i as u8)
            .ok_or("bad_command: no free keycode for this character")?;
        let set = |sym: u32| -> Result<(), String> {
            self.x
                .conn
                .change_keyboard_mapping(1, spare, per, &vec![sym; per_n])
                .map_err(e)?
                .check()
                .map_err(e)
        };
        if press {
            set(keysym)?;
            self.x.conn.sync().map_err(e)?;
            self.fake(kind, spare, 0, 0)?;
        } else {
            self.fake(kind, spare, 0, 0)?;
            self.x.conn.sync().map_err(e)?;
            set(0)?;
        }
        Ok(())
    }

    fn emit_op(&self, op: Op) -> Result<(), String> {
        match op {
            Op::Motion { x, y } => self.fake(xproto::MOTION_NOTIFY_EVENT, 0, x.floor() as i16, y.floor() as i16),
            Op::Button { button, press } => {
                let kind = if press {
                    xproto::BUTTON_PRESS_EVENT
                } else {
                    xproto::BUTTON_RELEASE_EVENT
                };
                self.fake(kind, keysyms::x_button(button), 0, 0)
            }
            Op::Scroll { x_button, count } => {
                for _ in 0..count {
                    self.fake(xproto::BUTTON_PRESS_EVENT, x_button, 0, 0)?;
                    self.fake(xproto::BUTTON_RELEASE_EVENT, x_button, 0, 0)?;
                }
                Ok(())
            }
            Op::Key { keysym, press } => self.key(keysym, press),
            Op::Sleep { ms } => {
                self.x.conn.flush().map_err(e)?;
                std::thread::sleep(std::time::Duration::from_millis(ms));
                Ok(())
            }
        }
    }

    fn check_shared_display_boundary(&self, events: &[PlannedEvent]) -> Result<(), String> {
        let Some(bounds) = self.shared_bounds else {
            return Err("off_target_window".into());
        };
        let cursor = self.x.pointer()?;
        let on_shared = |x: f64, y: f64| point_in_bounds(Point { x, y }, bounds);
        let focused = self.x.focused_window_on_display(bounds);
        input::require_on_target(events, (cursor.0 as f64, cursor.1 as f64), &on_shared, focused)
    }

    fn release_with(&mut self, events: Vec<PlannedEvent>) -> Result<Vec<String>, String> {
        if self.held.is_empty() {
            return Ok(Vec::new());
        }
        let names = self.held.names();
        self.held.clear();
        let mut first_err: Option<String> = None;
        for op in input::ops(&events)? {
            if let Err(err) = self.emit_op(op)
                && first_err.is_none()
            {
                first_err = Some(err);
            }
        }
        if let Err(err) = self.x.conn.sync().map_err(e)
            && first_err.is_none()
        {
            first_err = Some(err);
        }
        if let Some(err) = first_err {
            return Err(err);
        }
        Ok(names)
    }
}

impl Drop for XTestInput {
    fn drop(&mut self) {
        if !self.held.is_empty() {
            let _ = self.let_go();
        }
    }
}

impl Input for XTestInput {
    fn name(&self) -> &'static str {
        "xtest"
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        if mode != Mode::Drive {
            return input::ElementsOnly.post(events, mode, target);
        }
        if self.user_holds_modifier()? {
            return Err("bad_command: the user holds a modifier key".into());
        }
        self.check_shared_display_boundary(events)?;
        // Validate every key/character upfront before sending any OS event.
        let _ = input::ops(events)?;
        let mut slept = false;
        for ev in events {
            if slept && let Err(err) = self.check_shared_display_boundary(std::slice::from_ref(ev)) {
                let _ = self.let_go();
                return Err(err);
            }
            if matches!(ev, PlannedEvent::Sleep { .. }) {
                slept = true;
            }
            let ops = input::ops(std::slice::from_ref(ev))?;
            let mut held_char: Option<u32> = None;
            for op in ops {
                let res = self.emit_op(op.clone());
                match (&op, &res) {
                    (Op::Key { keysym, press: true }, Ok(())) if matches!(ev, PlannedEvent::Unicode { .. }) => {
                        held_char = Some(*keysym);
                    }
                    (Op::Key { keysym, press: false }, Ok(())) if held_char == Some(*keysym) => {
                        held_char = None;
                    }
                    _ => {}
                }
                if let Err(err) = res {
                    if let Some(sym) = held_char {
                        let _ = self.key(sym, false);
                    }
                    let _ = self.let_go();
                    return Err(err);
                }
            }
            self.held.apply(ev);
        }
        if let Err(err) = self.x.conn.sync().map_err(e) {
            let _ = self.let_go();
            return Err(err);
        }
        Ok("hid-events")
    }

    fn held(&self) -> Vec<String> {
        self.held.names()
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        let events = self.held.release_events();
        self.release_with(events)
    }

    fn let_go(&mut self) -> Result<Vec<String>, String> {
        let events = self.held.let_go_events();
        self.release_with(events)
    }
}

// ------------------------------------------------------------------ monitor

/// Start the XInput2 raw-event monitor on its own connection and thread.
pub fn start_monitor(tx: Sender<monitor::Signal>) -> Result<(), String> {
    let x = X11::connect()?;
    let v = x.conn.xinput_xi_query_version(2, 2).map_err(e)?.reply().map_err(e)?;
    if (v.major_version, v.minor_version) < (2, 0) {
        return Err("the X server lacks XInput 2".into());
    }
    let escape: Vec<u32> = x
        .keycodes_for(keysyms::ESCAPE)?
        .into_iter()
        .map(|(c, _)| c as u32)
        .collect();
    let devices = x
        .conn
        .xinput_xi_query_device(0u16)
        .map_err(e)?
        .reply()
        .map_err(e)?
        .infos;
    let xtest: Vec<u16> = devices
        .iter()
        .filter(|d| monitor::is_xtest_device(&String::from_utf8_lossy(&d.name)))
        .map(|d| d.deviceid)
        .collect();
    let mask = xinput::XIEventMask::RAW_KEY_PRESS
        | xinput::XIEventMask::RAW_KEY_RELEASE
        | xinput::XIEventMask::RAW_BUTTON_PRESS
        | xinput::XIEventMask::RAW_BUTTON_RELEASE
        | xinput::XIEventMask::RAW_MOTION;
    // Raw events are selected on the root for all master devices (id 1).
    x.conn
        .xinput_xi_select_events(
            x.root,
            &[xinput::EventMask {
                deviceid: 1,
                mask: vec![mask],
            }],
        )
        .map_err(e)?
        .check()
        .map_err(e)?;
    std::thread::Builder::new()
        .name("freefall-xi2-monitor".into())
        .spawn(move || {
            let start = Instant::now();
            loop {
                let Ok(event) = x.conn.wait_for_event() else { return };
                let t = start.elapsed().as_secs_f64();
                let raw = match event {
                    Event::XinputRawKeyPress(r) | Event::XinputRawKeyRelease(r) => {
                        Some((r.event_type, r.detail, r.sourceid))
                    }
                    Event::XinputRawButtonPress(r) | Event::XinputRawButtonRelease(r) | Event::XinputRawMotion(r) => {
                        Some((r.event_type, r.detail, r.sourceid))
                    }
                    _ => None,
                };
                if let Some((kind, detail, source)) = raw
                    && let Some(u) = monitor::from_raw(kind, detail, source, &escape, &xtest, t)
                    && tx.send(monitor::Signal::User(u)).is_err()
                {
                    return; // the session ended
                }
            }
        })
        .map_err(|err| format!("monitor thread: {err}"))?;
    Ok(())
}
