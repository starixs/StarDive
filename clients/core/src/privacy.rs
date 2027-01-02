//! What a client may capture and read.
//!
//! Single-screen capture only: the one display the user picked (default: the
//! display under the pointer at start). All other displays are strictly ignored.
//!
//! Accessibility reads never include secure (password) fields or anything under
//! them. The OS crates normalize roles (UI Automation control types, AT-SPI
//! roles) before calling in here.

use crate::protocol::{AxElement, Point};

/// One app instance. A pid alone can be reused; the start time pins it.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct TargetBinding {
    pub pid: u32,
    /// OS process start time (Windows: creation FILETIME, Linux: /proc start ticks).
    pub start_time: u64,
}

#[derive(Debug, Clone, PartialEq)]
pub enum CaptureScope {
    FullScreen { display: u32 },
}

impl CaptureScope {
    pub fn display(&self) -> u32 {
        match self {
            CaptureScope::FullScreen { display } => *display,
        }
    }
}

/// A top-level window as the OS lists it, rect in global points.
#[derive(Debug, Clone, PartialEq)]
pub struct WindowInfo {
    pub owner: TargetBinding,
    pub rect: [f64; 4],
    pub on_screen: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct CapturePlan {
    /// Area captured, `[x, y, w, h]` in global points.
    pub region: [f64; 4],
}

/// True when `point` lies inside `[x, y, w, h]` display bounds.
pub fn point_in_bounds(point: Point, bounds: [f64; 4]) -> bool {
    point.x.is_finite()
        && point.y.is_finite()
        && bounds[2] > 0.0
        && bounds[3] > 0.0
        && point.x >= bounds[0]
        && point.x < bounds[0] + bounds[2]
        && point.y >= bounds[1]
        && point.y < bounds[1] + bounds[3]
}

/// Decide what one frame may show (always the single shared display).
pub fn plan_capture(_scope: &CaptureScope, display_bounds: [f64; 4]) -> CapturePlan {
    CapturePlan { region: display_bounds }
}

/// Answers whether a pid is still the same process, and optionally which
/// process instance owns the foreground window.
pub trait ProcessProbe {
    fn start_time(&self, pid: u32) -> Option<u64>;
    /// Foreground process instance, if this OS probe supports reading it.
    /// `None` means unsupported; `Some(None)` means no readable foreground app.
    fn frontmost(&self) -> Option<Option<TargetBinding>> {
        None
    }
    /// Local-only window and focused-control evidence on the shared display.
    /// Never include pixels, text or field values. Unsupported backends cannot renew a question.
    fn question_focus_stamp(&self, _target: TargetBinding) -> Option<Vec<u8>> {
        None
    }
    /// The native reply editor took foreground directly from this verified window.
    fn editing_reply(&self, _stamp: &[u8]) -> bool {
        false
    }
    /// Process instance owning the visible top-level window at global physical `(x, y)`.
    /// `None` means unsupported; `Some(None)` means no readable owner at that point.
    fn process_at(&self, _x: i32, _y: i32) -> Option<Option<TargetBinding>> {
        None
    }
    /// Live OS cursor position in global display points/pixels, if readable.
    /// `None` means unsupported (e.g. headless fakes).
    fn pointer(&self) -> Option<Point> {
        None
    }
    /// Bundle/executable identifier for `binding` (only emitted on the wire
    /// when `frontmost_for_wire` permits naming `binding`).
    fn frontmost_bundle(&self, _binding: TargetBinding) -> Option<String> {
        None
    }
}

/// One accessibility node as an OS backend reads it, rect in frame pixels.
#[derive(Debug, Clone, PartialEq, Default)]
pub struct AxNode {
    /// Normalized role: button, field, link, tab, menuitem, cell, row, checkbox,
    /// radio, combobox, slider, text, image, group, window, ...
    pub role: String,
    pub title: Option<String>,
    pub label: Option<String>,
    pub placeholder: Option<String>,
    pub id: Option<String>,
    pub value: Option<String>,
    pub help: Option<String>,
    pub layer: Option<String>,
    pub enabled: bool,
    /// Whether the backend supports `type #N`, independently of press and focus.
    pub can_type: Option<bool>,
    /// Password or other protected text: never listed, nor anything under it.
    pub secure: bool,
    pub owner: Option<TargetBinding>,
    pub rect: [i64; 4],
    /// A dialog, sheet or alert (AT-SPI dialog, alert or file chooser; a UI
    /// Automation dialog or modal window). Its title and text become the
    /// `dialog` of every element under it, as on macOS: the gate reads an OK
    /// button under "Delete Report 12? This cannot be undone." as a delete.
    pub dialog: bool,
    /// The top-level window this node was read from; None when unknown.
    pub window: Option<i64>,
    pub children: Vec<AxNode>,
}

/// Longest `dialog` text, in characters (as on macOS).
pub const DIALOG_LIMIT: usize = 200;
/// Nodes read under a dialog for its text.
const DIALOG_NODES: usize = 80;

/// A dialog's title (its name, else its description), then the text nodes
/// under it, whitespace collapsed, repeats dropped, on one line and capped
/// at DIALOG_LIMIT characters. A bounded walk that never reads under a
/// secure field nor into another process's nodes.
pub fn dialog_text(d: &AxNode, binding: TargetBinding) -> String {
    let own = d
        .title
        .as_deref()
        .filter(|t| !t.trim().is_empty())
        .or(d.label.as_deref());
    let mut parts: Vec<&str> = own.into_iter().collect();
    let mut stack: Vec<&AxNode> = d.children.iter().rev().collect();
    let mut seen = 0;
    while let Some(n) = stack.pop() {
        if seen >= DIALOG_NODES {
            break;
        }
        seen += 1;
        if n.secure || n.owner != Some(binding) {
            continue; // and nothing under it
        }
        if n.role == "text"
            && let Some(t) = n.title.as_deref().or(n.value.as_deref())
        {
            parts.push(t);
        }
        stack.extend(n.children.iter().rev());
    }
    let mut out: Vec<String> = Vec::new();
    for p in parts {
        let p = p.split_whitespace().collect::<Vec<_>>().join(" ");
        if !p.is_empty() && !out.contains(&p) {
            out.push(p);
        }
    }
    out.join(" ").chars().take(DIALOG_LIMIT).collect()
}

pub const MAX_ELEMENTS: usize = 150;
const CONTROLS: [&str; 13] = [
    "button", "field", "link", "tab", "menuitem", "cell", "row", "checkbox", "radio", "combobox", "slider", "document",
    "terminal",
];
const CONTENT: [&str; 2] = ["text", "image"];

/// Build the numbered element table of the bound target: enabled controls,
/// then disabled ones, then text and images, each in reading order; at most
/// 150 (`truncated` when more). Nodes of other processes, secure fields and
/// their subtrees, and nodes whose centre is outside the frame are dropped.
pub fn element_table(roots: &[AxNode], binding: TargetBinding, frame: [u32; 2]) -> (Vec<AxElement>, bool) {
    type Found<'a> = Vec<(
        u8,
        &'a AxNode,
        Option<String>,
        Option<&'a str>,
        Option<String>,
        Option<String>,
    )>;
    let mut found: Found = Vec::new();
    /// `dialog`: the text of the innermost dialog `n` sits in. A dialog with
    /// no text keeps the one around it: the field is never dropped.
    #[allow(clippy::too_many_arguments)]
    fn walk<'a>(
        n: &'a AxNode,
        binding: TargetBinding,
        frame: [u32; 2],
        dialog: Option<&str>,
        row_id: Option<&'a str>,
        ancestor: Option<&str>,
        layer: Option<&str>,
        out: &mut Found<'a>,
    ) {
        if n.secure || n.owner != Some(binding) {
            return; // the whole subtree
        }
        let own_layer = n
            .layer
            .as_deref()
            .filter(|l| matches!(*l, "menu" | "popover" | "sheet" | "dialog"))
            .or_else(|| n.dialog.then_some("dialog"));
        let active_layer = own_layer.or(layer);
        let (cx, cy) = (n.rect[0] + n.rect[2] / 2, n.rect[1] + n.rect[3] / 2);
        let inside = cx >= 0 && cy >= 0 && cx < frame[0] as i64 && cy < frame[1] as i64;
        let group = if CONTROLS.contains(&n.role.as_str()) {
            Some(if n.enabled { 0 } else { 1 })
        } else if CONTENT.contains(&n.role.as_str()) {
            Some(2)
        } else {
            None
        };
        if let (Some(g), true) = (group, inside) {
            out.push((
                g,
                n,
                dialog.map(str::to_string),
                row_id,
                ancestor.map(str::to_string),
                active_layer.map(str::to_string),
            ));
        }
        let own = n.dialog.then(|| dialog_text(n, binding)).filter(|t| !t.is_empty());
        let inner = own.as_deref().or(dialog);
        let row_id = if n.role == "row" {
            n.id.as_deref().filter(|id| !id.is_empty()).or(row_id)
        } else {
            row_id
        };
        let is_named_container = n.layer.is_some()
            || n.dialog
            || matches!(
                n.role.as_str(),
                "group" | "row" | "list" | "toolbar" | "panel" | "menu" | "section" | "region"
            );
        let own_ancestor = if is_named_container {
            n.title
                .as_deref()
                .or(n.label.as_deref())
                .map(str::trim)
                .filter(|t| !t.is_empty())
        } else {
            None
        };
        let next_ancestor = own_ancestor.or(ancestor);
        for c in &n.children {
            walk(c, binding, frame, inner, row_id, next_ancestor, active_layer, out);
        }
    }
    for r in roots {
        walk(r, binding, frame, None, None, None, None, &mut found);
    }
    found.sort_by_key(|(g, n, _, _, _, layer)| (layer.is_none(), *g, n.rect[1], n.rect[0]));
    let truncated = found.len() > MAX_ELEMENTS;
    let table = found
        .into_iter()
        .take(MAX_ELEMENTS)
        .enumerate()
        .map(|(i, (_, n, dialog, row_id, ancestor, layer))| {
            let has_own_name = [
                n.title.as_deref(),
                n.label.as_deref(),
                n.placeholder.as_deref(),
                n.help.as_deref(),
            ]
            .into_iter()
            .flatten()
            .any(|s| !s.trim().is_empty());
            let ancestor = (!has_own_name)
                .then_some(ancestor)
                .flatten()
                .map(|a| a.chars().take(120).collect::<String>())
                .filter(|a| !a.is_empty());
            AxElement {
                local_row: row_id.map(Into::into),
                n: Some(i as u32 + 1),
                role: n.role.clone(),
                title: n.title.clone(),
                label: n.label.clone(),
                placeholder: n.placeholder.clone(),
                id: n.id.clone(),
                value: n.value.clone(),
                enabled: (!n.enabled).then_some(false),
                can_type: n.can_type,
                help: n.help.clone(),
                ancestor,
                dialog,
                layer,
                window: n.window,
                x: n.rect[0],
                y: n.rect[1],
                w: n.rect[2],
                h: n.rect[3],
            }
        })
        .collect();
    (table, truncated)
}

/// `client.state.frontmost_app`: always None on single-screen Rust clients.
pub fn frontmost_for_wire(_frontmost: Option<TargetBinding>, _scope: &CaptureScope) -> Option<String> {
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    const APP: TargetBinding = TargetBinding {
        pid: 42,
        start_time: 1000,
    };
    const OTHER: TargetBinding = TargetBinding { pid: 7, start_time: 5 };

    #[test]
    fn full_screen_is_the_only_scope_and_captures_the_display() {
        let plan = plan_capture(&CaptureScope::FullScreen { display: 1 }, [0.0, 0.0, 1920.0, 1080.0]);
        assert_eq!(
            plan,
            CapturePlan {
                region: [0.0, 0.0, 1920.0, 1080.0],
            }
        );
    }

    #[test]
    fn point_in_bounds_strictly_isolates_adjacent_displays() {
        let a = [0.0, 0.0, 1920.0, 1080.0];
        let b = [1920.0, 0.0, 1920.0, 1080.0];
        assert!(point_in_bounds(Point { x: 0.0, y: 0.0 }, a));
        assert!(point_in_bounds(Point { x: 1919.0, y: 1079.0 }, a));
        assert!(!point_in_bounds(Point { x: 1920.0, y: 500.0 }, a));
        assert!(point_in_bounds(Point { x: 1920.0, y: 500.0 }, b));
        assert!(!point_in_bounds(Point { x: 500.0, y: 500.0 }, b));
    }

    fn node(role: &str, title: &str, owner: TargetBinding, rect: [i64; 4]) -> AxNode {
        AxNode {
            role: role.into(),
            title: Some(title.into()),
            enabled: true,
            owner: Some(owner),
            rect,
            ..Default::default()
        }
    }

    #[test]
    fn element_table_holds_only_the_target_and_skips_secure_fields() {
        let mut login = node("group", "login", APP, [0, 0, 400, 300]);
        let mut password = node("field", "Password", APP, [10, 50, 200, 20]);
        password.secure = true;
        password.children.push(node("text", "inner", APP, [12, 52, 10, 10]));
        let mut disabled = node("button", "Later", APP, [10, 10, 50, 20]);
        disabled.enabled = false;
        login.children = vec![
            node("text", "Welcome", APP, [10, 0, 80, 10]),
            password,
            node("button", "Sign in", APP, [100, 100, 60, 20]),
            disabled,
            node("field", "User", APP, [10, 20, 200, 20]),
            node("button", "Other app", OTHER, [10, 200, 60, 20]),
            node("button", "Offscreen", APP, [5000, 5000, 10, 10]),
        ];
        let (table, truncated) = element_table(&[login], APP, [400, 300]);
        let names: Vec<_> = table
            .iter()
            .map(|e| (e.n.unwrap(), e.title.clone().unwrap(), e.enabled))
            .collect();
        assert_eq!(
            names,
            vec![
                (1, "User".to_string(), None),
                (2, "Sign in".to_string(), None),
                (3, "Later".to_string(), Some(false)),
                (4, "Welcome".to_string(), None),
            ]
        );
        assert!(!truncated);
        let many: Vec<AxNode> = (0..200).map(|i| node("button", "b", APP, [i, 0, 1, 1])).collect();
        let (table, truncated) = element_table(&many, APP, [400, 300]);
        assert_eq!((table.len(), truncated), (MAX_ELEMENTS, true));
    }

    #[test]
    fn elements_in_a_dialog_carry_its_title_and_text() {
        let mut win = node("window", "Reports", APP, [0, 0, 400, 300]);
        let mut dialog = node("group", "Delete report", APP, [50, 50, 300, 200]);
        dialog.dialog = true;
        let mut pw = node("field", "Password", APP, [60, 100, 100, 20]);
        pw.secure = true;
        pw.children.push(node("text", "hunter2", APP, [60, 100, 10, 10]));
        dialog.children = vec![
            node("text", "Delete  \"Report 12\"?", APP, [60, 60, 200, 20]),
            node("text", "This cannot\nbe undone.", APP, [60, 80, 200, 20]),
            node("text", "Delete report", APP, [60, 90, 200, 5]), // the title again: once
            pw,
            node("text", "Other app", OTHER, [60, 120, 50, 10]),
            node("button", "OK", APP, [60, 150, 50, 20]),
        ];
        win.children = vec![node("button", "New", APP, [10, 10, 50, 20]), dialog];
        let (table, _) = element_table(&[win], APP, [400, 300]);
        let ok = table.iter().find(|e| e.title.as_deref() == Some("OK")).unwrap();
        let text = "Delete report Delete \"Report 12\"? This cannot be undone.";
        assert_eq!(ok.dialog.as_deref(), Some(text));
        let new = table.iter().find(|e| e.title.as_deref() == Some("New")).unwrap();
        assert_eq!(new.dialog, None, "outside the dialog");
        assert!(
            serde_json::to_value(new).unwrap().get("dialog").is_none(),
            "omitted outside"
        );
        assert_eq!(serde_json::to_value(ok).unwrap()["dialog"], text);
    }

    #[test]
    fn dialog_text_is_capped_and_an_empty_inner_dialog_keeps_the_outer_one() {
        let mut outer = node("window", "Erase disk?", APP, [0, 0, 400, 300]);
        outer.dialog = true;
        let mut inner = node("group", "", APP, [0, 0, 400, 300]);
        inner.title = None;
        inner.dialog = true;
        inner.children = vec![node("button", "Erase", APP, [10, 10, 50, 20])];
        outer.children = vec![inner];
        let (table, _) = element_table(&[outer], APP, [400, 300]);
        assert_eq!(table[0].dialog.as_deref(), Some("Erase disk?"));
        let mut long = node("window", &"x".repeat(500), APP, [0, 0, 400, 300]);
        long.dialog = true;
        assert_eq!(dialog_text(&long, APP).chars().count(), DIALOG_LIMIT);
    }

    #[test]
    fn other_apps_names_never_reach_the_wire() {
        assert_eq!(
            frontmost_for_wire(Some(OTHER), &CaptureScope::FullScreen { display: 1 }),
            None
        );
    }
}
