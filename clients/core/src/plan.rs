//! @contract: docs/design/client-contract.md (§3.3 R-PLAN) & protocol/client-contract/plan_cases.json,platform_params.json — keep Windows/macOS symmetric
//! Frame pixels to global points, and a parsed line to the OS-neutral events
//! an input backend posts. Dry-run reports these as `observed.planned`.

use std::fmt;

use crate::lines::{Button, Line};

/// How the pixels of one frame map to global points.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Mapping {
    /// Area the frame shows, `[x, y, w, h]` in global points.
    pub region: [f64; 4],
    /// `[width, height]` of the frame in pixels.
    pub frame: [u32; 2],
}

impl Mapping {
    pub fn to_global(&self, px: i64, py: i64) -> Result<(f64, f64), String> {
        let [w, h] = self.frame;
        if px < 0 || py < 0 || px >= w as i64 || py >= h as i64 {
            return Err("bad_command: point outside the frame".into());
        }
        let sx = self.region[2] / w as f64;
        let sy = self.region[3] / h as f64;
        Ok((
            self.region[0] + (px as f64 + 0.5) * sx,
            self.region[1] + (py as f64 + 0.5) * sy,
        ))
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum PlannedEvent {
    MouseMove {
        x: f64,
        y: f64,
    },
    MouseDown {
        button: Button,
    },
    MouseUp {
        button: Button,
    },
    /// Wheel lines, positive up and left (CGEvent's sign, as the macOS
    /// client and the Python planner): `plan` turns the protocol's screenshot
    /// pixels (DY > 0 down, DX > 0 right) into these with [`scroll_lines`].
    Scroll {
        dx: i64,
        dy: i64,
    },
    KeyDown {
        key: String,
    },
    KeyUp {
        key: String,
    },
    /// Text typed as Unicode (no clipboard, no layout dependence).
    Unicode {
        text: String,
    },
    Sleep {
        ms: u64,
    },
}

impl fmt::Display for PlannedEvent {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let b = |b: &Button| match b {
            Button::Left => "left",
            Button::Right => "right",
            Button::Middle => "middle",
        };
        match self {
            PlannedEvent::MouseMove { x, y } => write!(f, "mouse_move {x:.1} {y:.1}"),
            PlannedEvent::MouseDown { button } => write!(f, "mouse_down {}", b(button)),
            PlannedEvent::MouseUp { button } => write!(f, "mouse_up {}", b(button)),
            PlannedEvent::Scroll { dx, dy } => write!(f, "scroll {dx} {dy}"),
            PlannedEvent::KeyDown { key } => write!(f, "key_down {key}"),
            PlannedEvent::KeyUp { key } => write!(f, "key_up {key}"),
            PlannedEvent::Unicode { text } => write!(f, "unicode {} chars", text.chars().count()),
            PlannedEvent::Sleep { ms } => write!(f, "sleep {ms}"),
        }
    }
}

/// What the agent holds down after the events it posted (drive mode): keys
/// pressed and not released (`hold control`), and mouse buttons. Input
/// backends keep one, leave these out of the "user holds a modifier" check,
/// and let go of all of them on Esc twice, takeover, a failed post and exit.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Held {
    keys: Vec<String>,
    buttons: Vec<Button>,
    /// Where the last posted move went, and where the first held button went
    /// down (global points): a stop lets go there.
    pointer: Option<(f64, f64)>,
    pressed_at: Option<(f64, f64)>,
}

/// `hold mouse right` parses to the key `mouse_right`: that button.
pub fn mouse_button(key: &str) -> Option<Button> {
    match key {
        "mouse_left" => Some(Button::Left),
        "mouse_right" => Some(Button::Right),
        "mouse_middle" => Some(Button::Middle),
        _ => None,
    }
}

fn button_name(b: Button) -> &'static str {
    match b {
        Button::Left => "mouse_left",
        Button::Right => "mouse_right",
        Button::Middle => "mouse_middle",
    }
}

/// Canonicalize cross-platform key aliases (`ctrl` -> `control`, `alt`/`opt` -> `option`,
/// `win`/`command`/`super`/`meta` -> `cmd`, `enter`/`ret` -> `return`, `esc` -> `escape`,
/// `backspace`/`bksp` -> `delete`, `del` -> `forwarddelete`).
pub fn canonical_plan_key(raw: &str) -> String {
    match raw.trim().to_lowercase().as_str() {
        "command" | "meta" | "super" | "win" | "windows" | "leftwin" | "leftcmd" | "leftcommand" | "leftwindows"
        | "⌘" => "cmd".into(),
        "rightcmd" | "rightcommand" | "rightwin" | "rightwindows" => "rightcmd".into(),
        "ctrl" | "ctl" | "leftctrl" | "leftcontrol" | "⌃" => "control".into(),
        "rightctrl" | "rightcontrol" => "rightcontrol".into(),
        "alt" | "opt" | "leftalt" | "leftoption" | "⌥" => "option".into(),
        "rightalt" | "rightoption" => "rightoption".into(),
        "leftshift" | "⇧" => "shift".into(),
        "rightshift" => "rightshift".into(),
        "enter" | "ret" | "↩" => "return".into(),
        "esc" => "escape".into(),
        "backspace" | "bksp" => "delete".into(),
        "del" => "forwarddelete".into(),
        "pgup" | "page_up" => "pageup".into(),
        "pgdn" | "page_down" => "pagedown".into(),
        "arrowleft" | "arrow_left" | "leftarrow" => "left".into(),
        "arrowright" | "arrow_right" | "rightarrow" => "right".into(),
        "arrowup" | "arrow_up" | "uparrow" => "up".into(),
        "arrowdown" | "arrow_down" | "downarrow" => "down".into(),
        "spacebar" => "space".into(),
        "minus" => "-".into(),
        "equal" | "equals" => "=".into(),
        "comma" => ",".into(),
        "period" => ".".into(),
        "slash" => "/".into(),
        "backslash" => "\\".into(),
        "semicolon" => ";".into(),
        "quote" => "'".into(),
        "backtick" | "grave" => "`".into(),
        "plus" => "+".into(),
        other => other.to_string(),
    }
}

fn is_modifier_key(canonical: &str) -> bool {
    matches!(
        canonical,
        "cmd" | "rightcmd" | "shift" | "rightshift" | "option" | "rightoption" | "control" | "rightcontrol" | "fn"
    )
}

impl Held {
    /// One event that went out (all of its OS records were accepted).
    pub fn apply(&mut self, e: &PlannedEvent) {
        match e {
            PlannedEvent::KeyDown { key } => {
                let k = canonical_plan_key(key);
                if !self.keys.contains(&k) {
                    self.keys.push(k);
                }
            }
            PlannedEvent::KeyUp { key } => {
                let k = canonical_plan_key(key);
                self.keys.retain(|held| held != &k);
            }
            PlannedEvent::MouseMove { x, y } => self.pointer = Some((*x, *y)),
            PlannedEvent::MouseDown { button } if !self.buttons.contains(button) => {
                if self.buttons.is_empty() {
                    self.pressed_at = self.pointer;
                }
                self.buttons.push(*button)
            }
            PlannedEvent::MouseUp { button } => {
                self.buttons.retain(|b| b != button);
                if self.buttons.is_empty() {
                    self.pressed_at = None;
                }
            }
            _ => {}
        }
    }
    pub fn is_empty(&self) -> bool {
        self.keys.is_empty() && self.buttons.is_empty()
    }
    pub fn has_key(&self, key: &str) -> bool {
        let k = canonical_plan_key(key);
        self.keys.iter().any(|held| held == &k)
    }
    pub fn has_button(&self, button: Button) -> bool {
        self.buttons.contains(&button)
    }
    pub fn keys(&self) -> &[String] {
        &self.keys
    }
    /// Names for `computer.input.nack` `released` and `client.state` `held`
    /// (the macOS client's names: keys, then mouse_left and friends).
    pub fn names(&self) -> Vec<String> {
        self.keys
            .iter()
            .cloned()
            .chain(self.buttons.iter().map(|b| button_name(*b).to_string()))
            .collect()
    }
    /// Events that let go of everything: buttons up first, then keys up in
    /// the reverse order they went down.
    pub fn release_events(&self) -> Vec<PlannedEvent> {
        self.buttons
            .iter()
            .map(|b| PlannedEvent::MouseUp { button: *b })
            .chain(self.keys.iter().rev().map(|k| PlannedEvent::KeyUp { key: k.clone() }))
            .collect()
    }
    /// What a stop (Esc twice, takeover, a failed post, exit) lets go with:
    /// a held button first moves back to where it went down, since a button
    /// fires where it is released, then everything goes up as in
    /// `release_events`. A `release all` line uses `release_events`: it ends
    /// a drag where the pointer is.
    pub fn let_go_events(&self) -> Vec<PlannedEvent> {
        let back = match self.pressed_at {
            Some((x, y)) if !self.buttons.is_empty() => Some(PlannedEvent::MouseMove { x, y }),
            _ => None,
        };
        back.into_iter().chain(self.release_events()).collect()
    }
    pub fn clear(&mut self) {
        self.keys.clear();
        self.buttons.clear();
        self.pressed_at = None;
    }
}

/// Screenshot pixels per scroll line: the macOS client's
/// `EventPlan.scrollPxPerLine` and the Python planner's `SCROLL_PX_PER_LINE`.
pub const SCROLL_PX_PER_LINE: i64 = 40;
/// Lines per wheel notch (detent): the brain's `NOTCH_PX` of 120 px is three
/// lines of 40 px, and Windows and the X11 toolkits scroll three lines a notch.
pub const LINES_PER_NOTCH: i64 = 3;

/// Wheel lines for a scroll of `pixels` screenshot pixels, the planners' rule:
/// `-round(pixels / 40)` with Python's half-to-even rounding, and one line the
/// right way for any small non-zero distance. Positive lines move up or left.
pub fn scroll_lines(pixels: i64) -> i64 {
    let lines = (pixels as f64 / SCROLL_PX_PER_LINE as f64).round_ties_even() as i64;
    if lines == 0 { -pixels.signum() } else { -lines }
}

/// Mode and display-scale options for [`plan_with`].
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct PlanOptions {
    /// True in Background mode (17 ms drag settle, 8 ms drag step).
    pub background: bool,
    /// Display backing scale (`>= 1.0`) so adaptive 2-point drag step counts
    /// measure logical points (`dist / 24.0`), matching macOS `EventPlan.swift`.
    pub scale: f64,
}

impl Default for PlanOptions {
    fn default() -> Self {
        Self {
            background: false,
            scale: 1.0,
        }
    }
}

/// Events for a pixel line (Drive defaults, stateless). Element lines go through
/// accessibility instead.
pub fn plan(line: &Line, map: &Mapping) -> Result<Vec<PlannedEvent>, String> {
    plan_with(line, map, None, PlanOptions::default())
}

/// Stateful event planner supporting Background drag timing, HiDPI logical-point
/// adaptive drag steps (`opts.scale`), and idempotent `hold` / `release` via `held`.
pub fn plan_with(
    line: &Line,
    map: &Mapping,
    held: Option<&mut Held>,
    opts: PlanOptions,
) -> Result<Vec<PlannedEvent>, String> {
    use PlannedEvent::*;
    let at = |x, y| map.to_global(x, y).map(|(x, y)| MouseMove { x, y });
    let click = |button: Button, n: u32| (0..n).flat_map(move |_| [MouseDown { button }, MouseUp { button }]);
    Ok(match line {
        Line::Move { x, y } => vec![at(*x, *y)?],
        Line::Click { x, y, button, count } => std::iter::once(at(*x, *y)?).chain(click(*button, *count)).collect(),
        Line::Double { x, y } => std::iter::once(at(*x, *y)?).chain(click(Button::Left, 2)).collect(),
        Line::Drag {
            x1,
            y1,
            x2,
            y2,
            waypoints,
        } => {
            let (ax, ay) = map.to_global(*x1, *y1)?;
            let (bx, by) = map.to_global(*x2, *y2)?;
            let settle = if opts.background {
                Sleep { ms: 17 }
            } else {
                Sleep { ms: 50 }
            };
            let mut evs = vec![MouseMove { x: ax, y: ay }, MouseDown { button: Button::Left }, settle];
            if waypoints.is_empty() {
                let scale = if opts.scale.is_finite() && opts.scale > 0.0 {
                    opts.scale
                } else {
                    1.0
                };
                let dist_pt = (bx - ax).hypot(by - ay) / scale;
                let steps = ((dist_pt / 24.0) as usize).clamp(8, 32);
                let drive_step_ms = if steps > 8 { 8 } else { 12 };
                let step_ms = if opts.background { 8 } else { drive_step_ms };
                for i in 1..=steps {
                    let (mx, my) = if i == steps {
                        (bx, by)
                    } else {
                        let t = i as f64 / steps as f64;
                        (ax + (bx - ax) * t, ay + (by - ay) * t)
                    };
                    evs.push(MouseMove { x: mx, y: my });
                    evs.push(Sleep { ms: step_ms });
                }
            } else {
                let mut pts = Vec::with_capacity(waypoints.len() + 2);
                pts.push((ax, ay));
                for (wx, wy) in waypoints {
                    pts.push(map.to_global(*wx, *wy)?);
                }
                pts.push((bx, by));
                let substeps = 2;
                for seg in pts.windows(2) {
                    let (sx, sy) = seg[0];
                    let (ex, ey) = seg[1];
                    for i in 1..=substeps {
                        let t = i as f64 / substeps as f64;
                        evs.push(MouseMove {
                            x: sx + (ex - sx) * t,
                            y: sy + (ey - sy) * t,
                        });
                        evs.push(Sleep { ms: 8 });
                    }
                }
            }
            evs.push(MouseUp { button: Button::Left });
            evs
        }
        Line::Scroll { x, y, dx, dy } => vec![
            at(*x, *y)?,
            Scroll {
                dx: scroll_lines(*dx),
                dy: scroll_lines(*dy),
            },
        ],
        Line::Type { text } => vec![Unicode { text: text.clone() }],
        Line::Press { keys } => {
            let norm: Vec<String> = keys.iter().map(|k| canonical_plan_key(k)).collect();
            let (mods, primaries): (Vec<String>, Vec<String>) = norm.iter().cloned().partition(|k| is_modifier_key(k));
            if primaries.is_empty() {
                norm.iter()
                    .map(|k| KeyDown { key: k.clone() })
                    .chain(norm.iter().rev().map(|k| KeyUp { key: k.clone() }))
                    .collect()
            } else {
                mods.iter()
                    .map(|k| KeyDown { key: k.clone() })
                    .chain(
                        primaries
                            .iter()
                            .flat_map(|k| [KeyDown { key: k.clone() }, KeyUp { key: k.clone() }]),
                    )
                    .chain(mods.iter().rev().map(|k| KeyUp { key: k.clone() }))
                    .collect()
            }
        }
        Line::Hold { key } => match mouse_button(key) {
            Some(button) => {
                if let Some(h) = held {
                    if h.has_button(button) {
                        vec![]
                    } else {
                        let ev = MouseDown { button };
                        h.apply(&ev);
                        vec![ev]
                    }
                } else {
                    vec![MouseDown { button }]
                }
            }
            None => {
                let k = canonical_plan_key(key);
                if let Some(h) = held {
                    if h.has_key(&k) {
                        vec![]
                    } else {
                        let ev = KeyDown { key: k };
                        h.apply(&ev);
                        vec![ev]
                    }
                } else {
                    vec![KeyDown { key: k }]
                }
            }
        },
        // `release all` releases everything held when stateful, or delegates to session when stateless.
        Line::Release { key } if key == "all" => {
            if let Some(h) = held {
                let evs = h.release_events();
                h.clear();
                evs
            } else {
                vec![]
            }
        }
        Line::Release { key } => match mouse_button(key) {
            Some(button) => {
                if let Some(h) = held {
                    if !h.has_button(button) {
                        vec![]
                    } else {
                        let ev = MouseUp { button };
                        h.apply(&ev);
                        vec![ev]
                    }
                } else {
                    vec![MouseUp { button }]
                }
            }
            None => {
                let k = canonical_plan_key(key);
                if let Some(h) = held {
                    if !h.has_key(&k) {
                        vec![]
                    } else {
                        let ev = KeyUp { key: k };
                        h.apply(&ev);
                        vec![ev]
                    }
                } else {
                    vec![KeyUp { key: k }]
                }
            }
        },
        Line::Wait { ms } => vec![Sleep { ms: *ms }],
        Line::PressElement { .. }
        | Line::TypeElement { .. }
        | Line::FocusElement { .. }
        | Line::Open { .. }
        | Line::NoInput { .. } => vec![],
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::lines::parse;

    #[test]
    fn multipoint_drag_visits_waypoints_in_order() {
        let line = parse("drag 10 20 30 40 50 60 70 80").unwrap();
        let evs = plan(&line, &MAP).unwrap();
        assert_eq!(evs[0], PlannedEvent::MouseMove { x: 105.25, y: 60.25 });
        assert_eq!(evs[1], PlannedEvent::MouseDown { button: Button::Left });
        assert_eq!(evs[2], PlannedEvent::Sleep { ms: 50 });
        let moves: Vec<(f64, f64)> = evs[3..]
            .iter()
            .filter_map(|e| match e {
                PlannedEvent::MouseMove { x, y } => Some((*x, *y)),
                _ => None,
            })
            .collect();
        assert_eq!(moves.len(), 6); // 3 segments * 2 substeps
        assert_eq!(moves[1], (115.25, 70.25));
        assert_eq!(moves[3], (125.25, 80.25));
        assert_eq!(moves[5], (135.25, 90.25));
        assert_eq!(evs.last(), Some(&PlannedEvent::MouseUp { button: Button::Left }));
    }

    #[test]
    fn two_point_drag_interpolates_adaptively() {
        // Short drag (global dist ~70.7) -> 8 steps with 12ms sleep
        let short = plan(&parse("drag 10 10 110 110").unwrap(), &MAP).unwrap();
        let short_moves = short
            .iter()
            .filter(|e| matches!(e, PlannedEvent::MouseMove { .. }))
            .count();
        assert_eq!(short_moves, 1 + 8); // initial move + 8 drag steps
        assert!(short.contains(&PlannedEvent::Sleep { ms: 12 }));

        // Long drag across full MAP width (global dist 600) -> 25 steps with 8ms sleep
        let long = plan(&parse("drag 0 200 1200 200").unwrap(), &MAP).unwrap();
        let long_moves = long
            .iter()
            .filter(|e| matches!(e, PlannedEvent::MouseMove { .. }))
            .count();
        assert_eq!(long_moves, 1 + 25);
        assert!(long.contains(&PlannedEvent::Sleep { ms: 8 }));
        assert_eq!(long.last(), Some(&PlannedEvent::MouseUp { button: Button::Left }));
    }

    const MAP: Mapping = Mapping {
        region: [100.0, 50.0, 640.0, 400.0],
        frame: [1280, 800],
    };

    #[test]
    fn maps_frame_pixels_into_the_region() {
        assert_eq!(MAP.to_global(0, 0).unwrap(), (100.25, 50.25));
        assert_eq!(MAP.to_global(1279, 799).unwrap(), (739.75, 449.75));
        assert!(MAP.to_global(1280, 0).is_err());
        assert!(MAP.to_global(-1, 0).is_err());
    }

    #[test]
    fn a_stop_lets_go_where_the_button_went_down() {
        let mut h = Held::default();
        for line in ["move 10 72", "hold mouse", "move 70 74"] {
            for e in plan(&parse(line).unwrap(), &MAP).unwrap() {
                h.apply(&e);
            }
        }
        let back = MAP.to_global(10, 72).unwrap();
        assert_eq!(
            h.let_go_events(),
            [
                PlannedEvent::MouseMove { x: back.0, y: back.1 },
                PlannedEvent::MouseUp { button: Button::Left }
            ]
        );
        // A `release all` line ends the drag where the pointer is.
        assert_eq!(h.release_events(), [PlannedEvent::MouseUp { button: Button::Left }]);
        h.apply(&PlannedEvent::MouseUp { button: Button::Left });
        assert!(h.let_go_events().is_empty());
    }

    #[test]
    fn scroll_pixels_become_signed_lines_like_the_other_planners() {
        // Public #322: the protocol's DX/DY are screenshot pixels (DY > 0
        // down), and every client wants wheel lines, positive up and left.
        for (dx, dy, lines_x, lines_y) in [
            (0, 360, 0, -9), // "scroll down": three notches of 120 px
            (120, -5, -3, 1),
            (-1, 0, 1, 0),
            (59, -60, -1, 2),
            (100, -100, -2, 2), // half lines round to even, as in the Python planner
        ] {
            let line = Line::Scroll { x: 0, y: 0, dx, dy };
            assert_eq!(
                plan(&line, &MAP).unwrap(),
                [
                    PlannedEvent::MouseMove { x: 100.25, y: 50.25 },
                    PlannedEvent::Scroll {
                        dx: lines_x,
                        dy: lines_y
                    },
                ]
            );
        }
        // The frame scale does not change the distance: lines, not pixels.
        assert_eq!(scroll_lines(0), 0);
        assert!(scroll_lines(i64::MIN) > 0);
        assert!(scroll_lines(i64::MAX) < 0);
    }

    #[test]
    fn plans_clicks_combos_and_text() {
        let click = plan(&parse("click 640 360").unwrap(), &MAP).unwrap();
        assert_eq!(
            click.iter().map(ToString::to_string).collect::<Vec<_>>(),
            ["mouse_move 420.2 230.2", "mouse_down left", "mouse_up left"]
        );
        let combo = plan(&parse("press cmd+shift+t").unwrap(), &MAP).unwrap();
        assert_eq!(
            combo.iter().map(ToString::to_string).collect::<Vec<_>>(),
            [
                "key_down cmd",
                "key_down shift",
                "key_down t",
                "key_up t",
                "key_up shift",
                "key_up cmd"
            ]
        );
        // The plan never carries typed text into logs, only its length.
        let typed = plan(&parse(r#"type "secret words""#).unwrap(), &MAP).unwrap();
        assert_eq!(typed[0].to_string(), "unicode 12 chars");
        assert!(plan(&parse("click 5000 5").unwrap(), &MAP).is_err());
    }

    #[test]
    fn held_tracks_holds_and_releases_in_reverse() {
        let mut h = Held::default();
        for line in [
            "hold control",
            "hold shift",
            "press a",
            "hold mouse",
            "hold mouse right",
            "release mouse right",
        ] {
            for e in plan(&parse(line).unwrap(), &MAP).unwrap() {
                h.apply(&e);
            }
        }
        assert_eq!(h.names(), ["control", "shift", "mouse_left"]);
        assert!(
            plan(&parse("release all").unwrap(), &MAP).unwrap().is_empty(),
            "the session releases all"
        );
        assert_eq!(
            h.release_events(),
            vec![
                PlannedEvent::MouseUp { button: Button::Left },
                PlannedEvent::KeyUp { key: "shift".into() },
                PlannedEvent::KeyUp { key: "control".into() },
            ]
        );
        h.apply(&PlannedEvent::KeyUp { key: "control".into() });
        assert_eq!(h.keys(), ["shift"]);
        h.clear();
        assert!(h.is_empty() && h.release_events().is_empty());
    }

    #[test]
    fn tdd_drag_interpolates_8_steps_and_press_orders_modifiers_first_and_normalizes_aliases() {
        let drag = plan(&parse("drag 0 0 80 0").unwrap(), &MAP).unwrap();
        let sleeps: Vec<u64> = drag
            .iter()
            .filter_map(|e| match e {
                PlannedEvent::Sleep { ms } => Some(*ms),
                _ => None,
            })
            .collect();
        // 50 ms settle after mouse_down + 8 interpolated move steps of 12 ms each.
        assert_eq!(sleeps, vec![50, 12, 12, 12, 12, 12, 12, 12, 12]);
        let moves: Vec<(f64, f64)> = drag
            .iter()
            .filter_map(|e| match e {
                PlannedEvent::MouseMove { x, y } => Some((*x, *y)),
                _ => None,
            })
            .collect();
        assert_eq!(moves.len(), 9, "start move + 8 interpolated drag moves");

        // `press t+ctrl` normalizes `ctrl` -> `control` and orders modifier before primary key.
        let chord = plan(&parse("press t+ctrl").unwrap(), &MAP).unwrap();
        assert_eq!(
            chord.iter().map(ToString::to_string).collect::<Vec<_>>(),
            ["key_down control", "key_down t", "key_up t", "key_up control"]
        );

        // `hold ctrl` normalizes to `control` so `release control` leaves zero stuck keys.
        let mut h = Held::default();
        for line in ["hold ctrl", "release control"] {
            for e in plan(&parse(line).unwrap(), &MAP).unwrap() {
                h.apply(&e);
            }
        }
        assert!(h.is_empty(), "normalized hold/release must leave Held empty: {h:?}");
    }

    #[test]
    fn background_drag_hidpi_logical_steps_and_stateful_idempotent_hold_release() {
        // Background 2-point drag: 17 ms settle, 8 ms per step.
        let bg_2pt = plan_with(
            &parse("drag 0 0 80 0").unwrap(),
            &MAP,
            None,
            PlanOptions {
                background: true,
                scale: 1.0,
            },
        )
        .unwrap();
        let bg_sleeps: Vec<u64> = bg_2pt
            .iter()
            .filter_map(|e| match e {
                PlannedEvent::Sleep { ms } => Some(*ms),
                _ => None,
            })
            .collect();
        assert_eq!(bg_sleeps, vec![17, 8, 8, 8, 8, 8, 8, 8, 8]);

        // HiDPI 2x display: 960 physical px drag = 480 logical pt -> 480 / 24 = 20 steps (not 32).
        let hidpi = Mapping {
            region: [0.0, 0.0, 2000.0, 2000.0],
            frame: [2000, 2000],
        };
        let drag_2x = plan_with(
            &parse("drag 20 40 980 40").unwrap(),
            &hidpi,
            None,
            PlanOptions {
                background: false,
                scale: 2.0,
            },
        )
        .unwrap();
        let move_count = drag_2x
            .iter()
            .filter(|e| matches!(e, PlannedEvent::MouseMove { .. }))
            .count();
        assert_eq!(move_count, 1 + 20);

        // Stateful idempotent hold / release / release all.
        let mut h = Held::default();
        let opts = PlanOptions::default();
        assert_eq!(
            plan_with(&parse("hold shift").unwrap(), &MAP, Some(&mut h), opts).unwrap(),
            vec![PlannedEvent::KeyDown { key: "shift".into() }]
        );
        assert!(
            plan_with(&parse("hold shift").unwrap(), &MAP, Some(&mut h), opts)
                .unwrap()
                .is_empty()
        );
        assert_eq!(
            plan_with(&parse("release shift").unwrap(), &MAP, Some(&mut h), opts).unwrap(),
            vec![PlannedEvent::KeyUp { key: "shift".into() }]
        );
        assert!(
            plan_with(&parse("release shift").unwrap(), &MAP, Some(&mut h), opts)
                .unwrap()
                .is_empty()
        );

        assert_eq!(
            plan_with(&parse("hold control").unwrap(), &MAP, Some(&mut h), opts).unwrap(),
            vec![PlannedEvent::KeyDown { key: "control".into() }]
        );
        assert_eq!(
            plan_with(&parse("hold mouse left").unwrap(), &MAP, Some(&mut h), opts).unwrap(),
            vec![PlannedEvent::MouseDown { button: Button::Left }]
        );
        assert_eq!(
            plan_with(&parse("release all").unwrap(), &MAP, Some(&mut h), opts).unwrap(),
            vec![
                PlannedEvent::MouseUp { button: Button::Left },
                PlannedEvent::KeyUp { key: "control".into() },
            ]
        );
        assert!(h.is_empty());
    }
}
