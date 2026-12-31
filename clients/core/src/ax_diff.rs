//! Cross-platform 9-step AX tree pruning and session-scoped incremental diff engine.
//!
//! Mirrors `src/freefall/stardive/ax_diff.py` and `app/Sources/FreefallCore/AXDiff.swift`,
//! verified against `tests/fixtures/ax_diff_parity.json`.

use serde::{Deserialize, Serialize};
use std::collections::HashMap;

pub const DEFAULT_MAX_NODES: usize = 60;
pub const DEFAULT_MOVE_THRESHOLD_NORM: i32 = 12;
pub const MAX_FIELD_CHARS: usize = 60;

#[derive(Debug, Clone, Default, Deserialize)]
pub struct AxTreeNode {
    pub role: String,
    pub subrole: Option<String>,
    pub title: Option<String>,
    pub label: Option<String>,
    pub placeholder: Option<String>,
    pub help: Option<String>,
    pub value: Option<String>,
    pub layer: Option<String>,
    pub enabled: Option<bool>,
    pub visible: Option<bool>,
    pub secure: Option<bool>,
    pub is_secure: Option<bool>,
    pub password: Option<bool>,
    pub rect: Option<Vec<f64>>,
    pub children: Option<Vec<AxTreeNode>>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct PrunedAxNode {
    pub role: String,
    pub name: String,
    pub value: String,
    pub enabled: bool,
    pub layer: String,
    pub x: i32,
    pub y: i32,
}

impl PrunedAxNode {
    pub fn fingerprint(&self) -> String {
        format!("{}|{}|{}", self.role, self.layer, self.name.to_lowercase())
    }

    pub fn format_line(&self, prefix: &str, id: &str) -> String {
        let mut parts = vec![format!("{prefix}{id}"), self.role.clone()];
        if !self.name.is_empty() {
            parts.push(quote(&self.name));
        }
        if !self.value.is_empty() {
            parts.push(format!("= {}", quote(&self.value)));
        }
        if !self.enabled {
            parts.push("(disabled)".to_string());
        }
        if !self.layer.is_empty() {
            parts.push(format!("(in {})", self.layer));
        }
        parts.push(format!("@{},{}", self.x, self.y));
        parts.join(" ")
    }
}

fn is_format_char(c: char) -> bool {
    matches!(
        c,
        '\u{00AD}'
            | '\u{200B}'..='\u{200F}'
            | '\u{202A}'..='\u{202E}'
            | '\u{2060}'..='\u{206F}'
            | '\u{FEFF}'
    )
}

fn clean_text(raw: Option<&str>, limit: usize) -> String {
    let Some(s) = raw else {
        return String::new();
    };
    let mut buf = String::with_capacity(s.len());
    for ch in s.chars() {
        if is_format_char(ch) {
            continue;
        }
        if ch.is_control() {
            buf.push(' ');
        } else {
            buf.push(ch);
        }
    }
    let collapsed = buf.split_whitespace().collect::<Vec<_>>().join(" ");
    collapsed.chars().take(limit).collect()
}

fn quote(text: &str) -> String {
    let escaped = text.replace('\\', "\\\\").replace('"', "\\\"");
    format!("\"{escaped}\"")
}

fn strip_link_url(name: &str) -> &str {
    if name.is_empty() {
        return "";
    }
    let low = name.to_lowercase();
    if low.contains("://") || low.starts_with("mailto:") {
        ""
    } else {
        name
    }
}

fn is_secure(node: &AxTreeNode) -> bool {
    node.role == "AXSecureTextField"
        || node.subrole.as_deref() == Some("AXSecureTextField")
        || node.secure == Some(true)
        || node.is_secure == Some(true)
        || node.password == Some(true)
}

fn layer_of(node: &AxTreeNode) -> &str {
    if let Some(explicit) = node.layer.as_deref() {
        if matches!(explicit, "menu" | "popover" | "sheet" | "dialog") {
            return explicit;
        }
    }
    match node.role.as_str() {
        "AXMenu" => return "menu",
        "AXPopover" => return "popover",
        "AXSheet" => return "sheet",
        "AXDialog" => return "dialog",
        _ => {}
    }
    match node.subrole.as_deref() {
        Some("AXDialog" | "AXSystemDialog" | "AXApplicationDialog" | "AXApplicationAlertDialog") => "dialog",
        _ => "",
    }
}

fn is_container_role(role: &str) -> bool {
    matches!(
        role,
        "AXWindow"
            | "AXApplication"
            | "AXGroup"
            | "AXScrollArea"
            | "AXSplitGroup"
            | "AXLayoutArea"
            | "AXGenericElement"
            | "AXWebArea"
            | "AXList"
            | "AXOutline"
            | "AXTable"
            | "AXToolbar"
            | "AXTabGroup"
            | "Pane"
            | "Group"
            | "Window"
            | "Document"
            | "AXMenu"
            | "AXPopover"
            | "AXSheet"
            | "AXDialog"
    )
}

fn is_static_text_role(role: &str) -> bool {
    matches!(role, "AXStaticText" | "Text")
}

fn canonical_role(raw: &str) -> String {
    let mapped = match raw {
        "AXButton" | "Button" => Some("button"),
        "AXCheckBox" | "CheckBox" => Some("checkbox"),
        "AXRadioButton" | "RadioButton" => Some("radio"),
        "AXMenuItem" | "MenuItem" => Some("menuitem"),
        "AXMenuButton" => Some("menubutton"),
        "AXPopUpButton" => Some("popup"),
        "ComboBox" | "AXComboBox" => Some("combobox"),
        "AXLink" | "Hyperlink" => Some("link"),
        "AXTab" | "TabItem" => Some("tab"),
        "AXTextField" | "Edit" | "field" => Some("textfield"),
        "AXTextArea" => Some("textarea"),
        "AXSearchField" => Some("search"),
        "AXSlider" | "Slider" => Some("slider"),
        "AXSwitch" => Some("switch"),
        "AXDisclosureTriangle" => Some("disclosure"),
        "AXCell" => Some("cell"),
        "AXRow" => Some("row"),
        "AXStaticText" | "Text" => Some("text"),
        _ => None,
    };
    if let Some(m) = mapped {
        return m.to_string();
    }
    let stripped = raw.strip_prefix("AX").unwrap_or(raw).to_lowercase();
    if stripped.is_empty() {
        "control".to_string()
    } else {
        stripped
    }
}

fn is_interactive_role(role: &str) -> bool {
    matches!(
        role,
        "button"
            | "checkbox"
            | "radio"
            | "menuitem"
            | "menubutton"
            | "popup"
            | "combobox"
            | "link"
            | "tab"
            | "textfield"
            | "textarea"
            | "search"
            | "slider"
            | "switch"
            | "disclosure"
            | "cell"
            | "row"
    )
}

fn is_label_target_role(role: &str) -> bool {
    matches!(
        role,
        "textfield" | "textarea" | "search" | "combobox" | "checkbox" | "radio" | "switch" | "slider" | "popup"
    )
}

fn own_name(node: &AxTreeNode) -> String {
    for candidate in [
        node.title.as_deref(),
        node.label.as_deref(),
        node.placeholder.as_deref(),
        node.help.as_deref(),
    ] {
        let cleaned = clean_text(candidate, MAX_FIELD_CHARS);
        if !cleaned.is_empty() {
            return cleaned;
        }
    }
    String::new()
}

fn round_ties_even(v: f64) -> i32 {
    v.round_ties_even() as i32
}

fn rect_center_norm(rect: Option<&[f64]>, frame_w: i32, frame_h: i32) -> Option<(i32, i32)> {
    let r = rect?;
    if r.len() != 4 || frame_w <= 0 || frame_h <= 0 || !r.iter().all(|v| v.is_finite()) {
        return None;
    }
    let (x, y, w, h) = (r[0], r[1], r[2], r[3]);
    if w <= 0.0 || h <= 0.0 {
        return None;
    }
    let cx = x + w / 2.0;
    let cy = y + h / 2.0;
    if !(0.0 <= cx && cx <= f64::from(frame_w) && 0.0 <= cy && cy <= f64::from(frame_h)) {
        return None;
    }
    let nx = round_ties_even(cx * 1000.0 / f64::from(frame_w)).clamp(0, 1000);
    let ny = round_ties_even(cy * 1000.0 / f64::from(frame_h)).clamp(0, 1000);
    Some((nx, ny))
}

pub fn prune_ax_tree(root: &AxTreeNode, frame_width: i32, frame_height: i32, max_nodes: usize) -> Vec<PrunedAxNode> {
    if frame_width <= 0 || frame_height <= 0 || max_nodes == 0 {
        return Vec::new();
    }
    let mut collected: Vec<(u8, u8, i32, i32, usize, PrunedAxNode)> = Vec::new();
    let mut order: usize = 0;

    fn walk(
        node: &AxTreeNode,
        inherited_layer: &str,
        pending_label: String,
        frame_w: i32,
        frame_h: i32,
        order: &mut usize,
        collected: &mut Vec<(u8, u8, i32, i32, usize, PrunedAxNode)>,
    ) -> String {
        if is_secure(node) {
            return String::new();
        }
        if node.visible == Some(false) {
            return pending_label;
        }
        let own_layer = layer_of(node);
        let layer = if own_layer.is_empty() {
            inherited_layer
        } else {
            own_layer
        };
        let children = node.children.as_deref().unwrap_or(&[]);

        if is_container_role(&node.role) {
            let mut carry = String::new();
            for child in children {
                carry = walk(child, layer, carry, frame_w, frame_h, order, collected);
            }
            return String::new();
        }

        if is_static_text_role(&node.role) {
            if rect_center_norm(node.rect.as_deref(), frame_w, frame_h).is_none() {
                return pending_label;
            }
            let text = own_name(node);
            return if text.is_empty() {
                clean_text(node.value.as_deref(), MAX_FIELD_CHARS)
            } else {
                text
            };
        }

        let Some((nx, ny)) = rect_center_norm(node.rect.as_deref(), frame_w, frame_h) else {
            return String::new();
        };
        let role = canonical_role(&node.role);
        let mut name = own_name(node);
        if name.is_empty() && is_label_target_role(&role) && !pending_label.is_empty() {
            name = pending_label;
        }
        if name.is_empty() {
            for child in children {
                if is_secure(child)
                    || child.visible == Some(false)
                    || !is_static_text_role(&child.role)
                    || rect_center_norm(child.rect.as_deref(), frame_w, frame_h).is_none()
                {
                    continue;
                }
                let t = own_name(child);
                let t = if t.is_empty() {
                    clean_text(child.value.as_deref(), MAX_FIELD_CHARS)
                } else {
                    t
                };
                if !t.is_empty() {
                    name = t;
                    break;
                }
            }
        }
        let raw_name = name.clone();
        let mut val = clean_text(node.value.as_deref(), MAX_FIELD_CHARS);
        if role == "link" {
            let clean_label = strip_link_url(&name);
            name = if clean_label.is_empty() {
                String::new()
            } else {
                format!("[{clean_label}](link)")
            };
            val.clear();
        }
        if !val.is_empty() && val == name {
            val.clear();
        }
        if !is_interactive_role(&role) && name.is_empty() && val.is_empty() {
            return String::new();
        }
        let enabled = node.enabled != Some(false);
        let pruned = PrunedAxNode {
            role,
            name,
            value: val,
            enabled,
            layer: layer.to_string(),
            x: nx,
            y: ny,
        };
        let cur_order = *order;
        *order += 1;
        collected.push((
            u8::from(layer.is_empty()),
            u8::from(!enabled),
            ny / 8,
            nx,
            cur_order,
            pruned,
        ));

        let mut carry = String::new();
        for child in children {
            if is_secure(child) {
                continue;
            }
            let c_text = own_name(child);
            let c_text = if c_text.is_empty() {
                clean_text(child.value.as_deref(), MAX_FIELD_CHARS)
            } else {
                c_text
            };
            if is_static_text_role(&child.role) && !c_text.is_empty() && c_text == raw_name {
                continue;
            }
            carry = walk(child, layer, carry, frame_w, frame_h, order, collected);
        }
        String::new()
    }

    walk(
        root,
        "",
        String::new(),
        frame_width,
        frame_height,
        &mut order,
        &mut collected,
    );
    collected.sort_by_key(|item| (item.0, item.1, item.2, item.3, item.4));
    collected.into_iter().take(max_nodes).map(|item| item.5).collect()
}

pub struct AxDiffTracker {
    move_threshold_norm: i32,
    next_id: usize,
    previous_order: Vec<String>,
    previous: HashMap<String, (String, PrunedAxNode)>,
}

impl AxDiffTracker {
    pub fn new(move_threshold_norm: i32) -> Self {
        Self {
            move_threshold_norm: move_threshold_norm.max(0),
            next_id: 1,
            previous_order: Vec::new(),
            previous: HashMap::new(),
        }
    }

    pub fn reset(&mut self) {
        self.next_id = 1;
        self.previous_order.clear();
        self.previous.clear();
    }

    fn changed(&self, old: &PrunedAxNode, new: &PrunedAxNode) -> bool {
        if old.name != new.name || old.value != new.value || old.enabled != new.enabled || old.layer != new.layer {
            return true;
        }
        (old.x - new.x).abs() > self.move_threshold_norm || (old.y - new.y).abs() > self.move_threshold_norm
    }

    pub fn update(&mut self, nodes: &[PrunedAxNode]) -> Vec<String> {
        let mut counts: HashMap<String, usize> = HashMap::new();
        let mut next_order: Vec<String> = Vec::with_capacity(nodes.len());
        let mut next_state: HashMap<String, (String, PrunedAxNode)> = HashMap::new();
        let mut lines: Vec<String> = Vec::new();

        for node in nodes {
            let fp = node.fingerprint();
            let idx = *counts.get(&fp).unwrap_or(&0);
            counts.insert(fp.clone(), idx + 1);
            let key = format!("{fp}#{idx}");
            next_order.push(key.clone());
            if let Some((cid, prev_node)) = self.previous.get(&key) {
                let cid = cid.clone();
                if self.changed(prev_node, node) {
                    lines.push(node.format_line("~", &cid));
                    next_state.insert(key, (cid, node.clone()));
                } else {
                    // Retain last emitted coordinates so cumulative drift triggers an update.
                    next_state.insert(key, (cid, prev_node.clone()));
                }
            } else {
                let cid = format!("c{}", self.next_id);
                self.next_id += 1;
                lines.push(node.format_line("+", &cid));
                next_state.insert(key, (cid, node.clone()));
            }
        }
        for key in &self.previous_order {
            if !next_state.contains_key(key) {
                if let Some((cid, _)) = self.previous.get(key) {
                    lines.push(format!("-{cid}"));
                }
            }
        }
        self.previous_order = next_order;
        self.previous = next_state;
        lines
    }
}
