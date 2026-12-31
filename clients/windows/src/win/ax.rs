//! UI Automation on the bound target only: ElementFromHandleBuildCache on each
//! of the target's top-level windows with one cache request (control view,
//! subtree), then `uia::to_ax`. Field values are read afterwards for plain
//! text fields only; a password field, and anything under one, is never read.
//!
//! A Store app is read from its CoreWindow (winlist::owner), never from the
//! frame host that draws every Store app.
//!
//! Acting never touches the pointer: InvokePattern, TogglePattern,
//! SelectionItemPattern, ExpandCollapsePattern, ValuePattern.SetValue and
//! SetFocus on the element the session picked from the table, and as the last
//! press choice LegacyIAccessible DoDefaultAction (classic Win32 controls with
//! none of those patterns). One action is chosen in `uia::plan_act`; never a
//! password field.

use std::collections::HashSet;
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Accessibility, AxAction, Inspection, VisibleControlOutcome, VisibleControlsTable};
use freefall_client_core::privacy::{AxNode, TargetBinding};
use freefall_client_core::protocol::{AxElement, Mode};
use windows::Win32::Foundation::POINT;
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, CUIAutomation8, IUIAutomation, IUIAutomation2, IUIAutomationCacheRequest, IUIAutomationElement,
    IUIAutomationExpandCollapsePattern, IUIAutomationInvokePattern, IUIAutomationLegacyIAccessiblePattern,
    IUIAutomationSelectionItemPattern, IUIAutomationTextPattern, IUIAutomationTogglePattern, IUIAutomationValuePattern,
    TextPatternRangeEndpoint_End, TextPatternRangeEndpoint_Start, TreeScope_Subtree, UIA_AutomationIdPropertyId,
    UIA_BoundingRectanglePropertyId, UIA_ClassNamePropertyId, UIA_ControlTypePropertyId, UIA_CustomControlTypeId,
    UIA_ExpandCollapsePatternId, UIA_GroupControlTypeId, UIA_HelpTextPropertyId, UIA_InvokePatternId,
    UIA_IsDialogPropertyId, UIA_IsEnabledPropertyId, UIA_IsPasswordPropertyId, UIA_LegacyIAccessiblePatternId,
    UIA_NamePropertyId, UIA_PROPERTY_ID, UIA_PaneControlTypeId, UIA_ProcessIdPropertyId,
    UIA_SelectionItemPatternId, UIA_TextPatternId, UIA_TogglePatternId, UIA_ValuePatternId,
    UIA_WindowIsModalPropertyId,
};
use windows::Win32::UI::HiDpi::{
    DPI_AWARENESS_CONTEXT, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetThreadDpiAwarenessContext,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GA_ROOT, GetAncestor, GetForegroundWindow, IsWindowVisible, SetForegroundWindow, WindowFromPhysicalPoint,
};
use windows::core::{BSTR, Interface};

use super::{monitor, probe};
use crate::drive_readback::{DRIVE_TYPE_MAX_AX_CHARS, text_insertion_verified};
use crate::uia::{self, Patterns, UiaAct, UiaElement, property};
use crate::winlist;

// The pure module's ids are the SDK's: checked when this compiles for Windows.
const _: () = {
    assert!(UIA_BoundingRectanglePropertyId.0 == property::BOUNDING_RECTANGLE);
    assert!(UIA_ProcessIdPropertyId.0 == property::PROCESS_ID);
    assert!(UIA_ControlTypePropertyId.0 == property::CONTROL_TYPE);
    assert!(UIA_NamePropertyId.0 == property::NAME);
    assert!(UIA_IsEnabledPropertyId.0 == property::IS_ENABLED);
    assert!(UIA_AutomationIdPropertyId.0 == property::AUTOMATION_ID);
    assert!(UIA_HelpTextPropertyId.0 == property::HELP_TEXT);
    assert!(UIA_IsPasswordPropertyId.0 == property::IS_PASSWORD);
    assert!(UIA_ClassNamePropertyId.0 == property::CLASS_NAME);
    assert!(UIA_WindowIsModalPropertyId.0 == property::WINDOW_IS_MODAL);
    assert!(UIA_IsDialogPropertyId.0 == property::IS_DIALOG);
    assert!(UIA_CustomControlTypeId.0 == uia::control::CUSTOM);
    assert!(UIA_GroupControlTypeId.0 == uia::control::GROUP);
    assert!(UIA_PaneControlTypeId.0 == uia::control::PANE);
};

/// Bounds of one read, so a huge app cannot stall the session.
const MAX_NODES: usize = 3000;
const MAX_DEPTH: usize = 40;

fn uia_init_err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("mode_unavailable: uia {what}: {e}")
}

fn uia_act_err(code: &'static str, what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("{code}: {what}: {e}")
}

/// A cached boolean property; false when it is not cached, not supported or
/// not a boolean.
unsafe fn cached_bool(e: &IUIAutomationElement, id: i32) -> bool {
    // SAFETY: a cached read on an element from this thread's UIA client.
    unsafe { e.GetCachedPropertyValue(UIA_PROPERTY_ID(id)) }
        .ok()
        .and_then(|v| bool::try_from(&v).ok())
        .unwrap_or(false)
}

struct VisibleEntry {
    raw: AxElement,
    labeled: AxElement,
}

fn random_short_id() -> Result<String, String> {
    freefall_client_core::owner::random_hex().map(|mut s| {
        s.truncate(32);
        s
    })
}

fn normalize_root_hwnd(h: windows::Win32::Foundation::HWND) -> windows::Win32::Foundation::HWND {
    if h.0.is_null() {
        return h;
    }
    // SAFETY: read-only root ancestor lookup.
    let root = unsafe { GetAncestor(h, GA_ROOT) };
    if root.0.is_null() { h } else { root }
}

unsafe fn is_non_password_chain(uia: &IUIAutomation, leaf: &IUIAutomationElement, pid: u32) -> bool {
    unsafe {
        let Ok(walker) = uia.RawViewWalker() else {
            return false;
        };
        let mut current = leaf.clone();
        for _ in 0..32 {
            if !current.CurrentIsPassword().is_ok_and(|b| !b.as_bool()) {
                return false;
            }
            let Ok(parent) = walker.GetParentElement(&current) else {
                break;
            };
            if parent.CurrentProcessId().ok().map(|p| p as u32) != Some(pid) {
                break;
            }
            current = parent;
        }
        true
    }
}

unsafe fn is_web_dom_element(uia: &IUIAutomation, leaf: &IUIAutomationElement, pid: u32) -> bool {
    unsafe {
        let Ok(walker) = uia.ControlViewWalker() else {
            // Fail closed to SendInput fallback if the UIA tree walker cannot be acquired.
            return true;
        };
        let framework_id = leaf.CurrentFrameworkId().map(|s| s.to_string()).unwrap_or_default();
        let mut ancestor_types = Vec::with_capacity(16);
        let mut current = leaf.clone();
        let mut walk_completed = false;
        for _ in 0..MAX_DEPTH {
            let Ok(parent) = walker.GetParentElement(&current) else {
                walk_completed = true;
                break;
            };
            if parent.CurrentProcessId().ok().map(|p| p as u32) != Some(pid) {
                walk_completed = true;
                break;
            }
            let Ok(ct) = parent.CurrentControlType() else {
                return true;
            };
            ancestor_types.push(ct.0);
            if ct.0 == uia::control::DOCUMENT {
                return true;
            }
            current = parent;
        }
        uia::is_web_dom_text_context(&framework_id, &ancestor_types, walk_completed)
    }
}

unsafe fn is_visible_element_at(uia: &IUIAutomation, expected: &IUIAutomationElement, pt: POINT, pid: u32) -> bool {
    unsafe {
        let Ok(mut hit) = uia.ElementFromPoint(pt) else {
            return false;
        };
        for _ in 0..4 {
            if hit.CurrentProcessId().ok().map(|p| p as u32) != Some(pid)
                || !hit.CurrentIsPassword().is_ok_and(|pw| !pw.as_bool())
            {
                return false;
            }
            if uia.CompareElements(&hit, expected).is_ok_and(|same| same.as_bool()) {
                return true;
            }
            let Ok(kind) = hit.CurrentControlType() else {
                return false;
            };
            let role = uia::role(kind.0);
            if matches!(
                role,
                "button" | "link" | "tab" | "menuitem" | "checkbox" | "radio" | "combobox" | "field"
            ) {
                return false;
            }
            let Ok(parent) = uia.ControlViewWalker().and_then(|w| w.GetParentElement(&hit)) else {
                return false;
            };
            hit = parent;
        }
        false
    }
}

struct VisibleSnapshot {
    token: String,
    target: TargetBinding,
    hwnd: isize,
    region: [f64; 4],
    frame: [u32; 2],
    created: Instant,
    roots: Vec<UiaElement>,
    store: Vec<IUIAutomationElement>,
    entries: Vec<VisibleEntry>,
}

struct PhysicalDpi(DPI_AWARENESS_CONTEXT);

impl PhysicalDpi {
    fn enter() -> Result<Self, String> {
        // SAFETY: restores the prior DPI context in Drop on the same thread.
        let old = unsafe { SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) };
        if old.0.is_null() {
            return Err("event_creation_failed: dpi".into());
        }
        Ok(Self(old))
    }
}

impl Drop for PhysicalDpi {
    fn drop(&mut self) {
        // SAFETY: non-null prior context on this thread.
        unsafe {
            let _ = SetThreadDpiAwarenessContext(self.0);
        }
    }
}

fn is_own_process(pid: u32) -> bool {
    pid == std::process::id()
        || probe::image_path(pid).is_some_and(|path| path.to_ascii_lowercase().ends_with("\\stardivedesktop.exe"))
}

enum PressAttempt {
    Unsupported,
    Dispatched(Instant),
    AmbiguousFailure(Instant),
}

unsafe fn try_invoke_press_act(
    el: &IUIAutomationElement,
    act: &UiaAct,
    verify: impl FnOnce() -> Result<(), String>,
) -> Result<PressAttempt, String> {
    // Acquire the requested UIA pattern BEFORE verifying or sampling `Instant::now()`
    // so a missing pattern produces zero side effects (`PressAttempt::Unsupported`).
    unsafe {
        match act {
            UiaAct::Invoke => {
                let Ok(p) = el.GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId) else {
                    return Ok(PressAttempt::Unsupported);
                };
                verify()?;
                super::interrupt::check()?;
                let at = Instant::now();
                Ok(match p.Invoke() {
                    Ok(()) => PressAttempt::Dispatched(at),
                    Err(_) => PressAttempt::AmbiguousFailure(at),
                })
            }
            UiaAct::Toggle => {
                let Ok(p) = el.GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId) else {
                    return Ok(PressAttempt::Unsupported);
                };
                verify()?;
                super::interrupt::check()?;
                let at = Instant::now();
                Ok(match p.Toggle() {
                    Ok(()) => PressAttempt::Dispatched(at),
                    Err(_) => PressAttempt::AmbiguousFailure(at),
                })
            }
            UiaAct::Select => {
                let Ok(p) = el.GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                else {
                    return Ok(PressAttempt::Unsupported);
                };
                verify()?;
                super::interrupt::check()?;
                let at = Instant::now();
                Ok(match p.Select() {
                    Ok(()) => PressAttempt::Dispatched(at),
                    Err(_) => PressAttempt::AmbiguousFailure(at),
                })
            }
            UiaAct::Expand => {
                let Ok(p) = el.GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                else {
                    return Ok(PressAttempt::Unsupported);
                };
                verify()?;
                super::interrupt::check()?;
                let at = Instant::now();
                Ok(match p.Expand() {
                    Ok(()) => PressAttempt::Dispatched(at),
                    Err(_) => PressAttempt::AmbiguousFailure(at),
                })
            }
            UiaAct::DefaultAction => {
                let Ok(p) =
                    el.GetCurrentPatternAs::<IUIAutomationLegacyIAccessiblePattern>(UIA_LegacyIAccessiblePatternId)
                else {
                    return Ok(PressAttempt::Unsupported);
                };
                verify()?;
                super::interrupt::check()?;
                let at = Instant::now();
                Ok(match p.DoDefaultAction() {
                    Ok(()) => PressAttempt::Dispatched(at),
                    Err(_) => PressAttempt::AmbiguousFailure(at),
                })
            }
            UiaAct::Focus | UiaAct::SetValue(_) => Ok(PressAttempt::Unsupported),
        }
    }
}

unsafe fn is_collapsed_caret_at_end(el: &IUIAutomationElement) -> bool {
    unsafe {
        let Ok(tp) = el.GetCurrentPatternAs::<IUIAutomationTextPattern>(UIA_TextPatternId) else {
            return false;
        };
        let Ok(sel) = tp.GetSelection() else {
            return false;
        };
        if sel.Length().unwrap_or(0) != 1 {
            return false;
        }
        let Ok(range) = sel.GetElement(0) else {
            return false;
        };
        let Ok(doc) = tp.DocumentRange() else {
            return false;
        };
        range.CompareEndpoints(TextPatternRangeEndpoint_Start, &doc, TextPatternRangeEndpoint_End) == Ok(0)
            && range.CompareEndpoints(TextPatternRangeEndpoint_End, &doc, TextPatternRangeEndpoint_End) == Ok(0)
    }
}

pub struct WinAx {
    /// Background mode (#747) also refuses explicit focus actions in plan_act.
    background: bool,
    display_spec: Option<String>,
    uia: IUIAutomation,
    cache: IUIAutomationCacheRequest,
    /// Live elements of the last read, indexed by `UiaElement::handle`.
    store: Vec<IUIAutomationElement>,
    last: Vec<UiaElement>,
    explorer: bool,
    posted_at: Option<Instant>,
    visible_snapshot: Option<VisibleSnapshot>,
    risk_probe: super::ax_guard::WinRiskProbe,
}

impl WinAx {
    pub fn new(background: bool) -> Result<WinAx, String> {
        Self::with_display(background, None)
    }

    pub fn with_display(background: bool, display_spec: Option<String>) -> Result<WinAx, String> {
        // SAFETY: COM is initialized (MTA) by win::init.
        unsafe {
            // UIA normally focuses the element before actions such as SetValue and Invoke.
            // Adapted from @claudeYang-codex in https://github.com/walidboulanouar/freefall/pull/2584.
            let (class, name) = if background {
                (&CUIAutomation8, "CUIAutomation8")
            } else {
                (&CUIAutomation, "CUIAutomation")
            };
            let uia: IUIAutomation = CoCreateInstance(class, None, CLSCTX_INPROC_SERVER).map_err(uia_init_err(name))?;
            if background {
                let options = uia.cast::<IUIAutomation2>().map_err(uia_init_err("IUIAutomation2"))?;
                options
                    .SetAutoSetFocus(false)
                    .map_err(uia_init_err("disable UIA auto-focus"))?;
                if options
                    .AutoSetFocus()
                    .map_err(uia_init_err("read UIA auto-focus"))?
                    .as_bool()
                {
                    return Err("background_focus: automatic focus is still enabled in background mode".into());
                }
            }
            let cache = uia.CreateCacheRequest().map_err(uia_init_err("cache request"))?;
            for id in property::CACHED {
                cache
                    .AddProperty(UIA_PROPERTY_ID(id))
                    .map_err(uia_init_err("cache property"))?;
            }
            for id in property::DIALOG {
                // An older system refuses IsDialog: the others still tell a dialog.
                let _ = cache.AddProperty(UIA_PROPERTY_ID(id));
            }
            cache
                .SetTreeScope(TreeScope_Subtree)
                .map_err(uia_init_err("tree scope"))?;
            cache
                .SetTreeFilter(&uia.ControlViewCondition().map_err(uia_init_err("control view"))?)
                .map_err(uia_init_err("tree filter"))?;
            Ok(WinAx {
                background,
                display_spec: display_spec.clone(),
                uia,
                cache,
                store: Vec::new(),
                last: Vec::new(),
                explorer: false,
                posted_at: None,
                visible_snapshot: None,
                risk_probe: super::ax_guard::WinRiskProbe::with_display(display_spec),
            })
        }
    }

    /// One cached element to the pure struct; its value read only when allowed.
    /// `top_window`: the window whose tree this is.
    fn read(
        &mut self,
        e: &IUIAutomationElement,
        top_window: isize,
        under_password: bool,
        depth: usize,
    ) -> Result<UiaElement, String> {
        // SAFETY: cached reads on an element from this thread's UIA client.
        unsafe {
            let control_type = e.CachedControlType().map(|c| c.0).unwrap_or(0); // unknown: "group", never listed as a control
            let is_password = e.CachedIsPassword().map(|b| b.as_bool()).unwrap_or(true); // unknown: treat as secret
            let r = e.CachedBoundingRectangle().unwrap_or_default();
            let mut out = UiaElement {
                handle: self.store.len(),
                control_type,
                name: e.CachedName().map(|s| s.to_string()).unwrap_or_default(),
                automation_id: e.CachedAutomationId().map(|s| s.to_string()).unwrap_or_default(),
                help_text: e.CachedHelpText().map(|s| s.to_string()).unwrap_or_default(),
                is_enabled: e.CachedIsEnabled().map(|b| b.as_bool()).unwrap_or(false),
                is_password,
                process_id: e.CachedProcessId().unwrap_or(0) as u32,
                top_window,
                class_name: e.CachedClassName().map(|s| s.to_string()).unwrap_or_default(),
                is_dialog: cached_bool(e, property::IS_DIALOG),
                is_modal: cached_bool(e, property::WINDOW_IS_MODAL),
                // Screen rect for now; mapped to frame pixels by `tree`.
                rect: [
                    r.left as i64,
                    r.top as i64,
                    (r.right - r.left) as i64,
                    (r.bottom - r.top) as i64,
                ],
                ..Default::default()
            };
            self.store.push(e.clone());
            if uia::reads_value(control_type, is_password, under_password)
                && let Ok(p) = e.GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                && let Ok(v) = p.CurrentValue()
            {
                out.value = Some(uia::clip_value(&v.to_string()));
            }
            if depth < MAX_DEPTH
                && self.store.len() < MAX_NODES
                && let Ok(children) = e.GetCachedChildren()
            {
                let n = children.Length().unwrap_or(0);
                for i in 0..n {
                    if self.store.len() >= MAX_NODES {
                        break;
                    }
                    if let Ok(c) = children.GetElement(i) {
                        let child = self.read(&c, top_window, under_password || is_password, depth + 1)?;
                        out.children.push(child);
                    }
                }
            }
            Ok(out)
        }
    }

    fn patterns(e: &IUIAutomationElement) -> Patterns {
        // SAFETY: pattern queries on a live element; failures mean "not supported".
        unsafe {
            Patterns {
                invoke: e
                    .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                    .is_ok(),
                toggle: e
                    .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                    .is_ok(),
                selection_item: e
                    .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                    .is_ok(),
                expand_collapse: e
                    .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                    .is_ok(),
                value: e
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .is_ok(),
                default_action: e
                    .GetCurrentPatternAs::<IUIAutomationLegacyIAccessiblePattern>(UIA_LegacyIAccessiblePatternId)
                    .and_then(|p| p.CurrentDefaultAction())
                    .is_ok_and(|a| !a.is_empty()),
            }
        }
    }
}

fn map_rects(e: &mut UiaElement, region: [f64; 4], frame: [u32; 2]) {
    let r = e.rect;
    e.rect = uia::frame_rect([r[0] as f64, r[1] as f64, r[2] as f64, r[3] as f64], region, frame);
    for c in &mut e.children {
        map_rects(c, region, frame);
    }
}

impl WinAx {
    fn read_windows(
        &mut self,
        target: TargetBinding,
        region: [f64; 4],
        frame: [u32; 2],
        only: Option<isize>,
        folder_evidence: bool,
    ) -> Result<Vec<AxNode>, String> {
        self.store.clear();
        self.last.clear();
        self.explorer = false;
        if probe::start_time(target.pid) != Some(target.start_time) {
            return Err("stale_target: target app exited".into());
        }
        // Only the target's own top-level business roots: no other process is
        // read, provable IME tool overlays are skipped, and File Explorer's
        // desktop and taskbars are left out (winlist::ax_windows).
        let raws = probe::raw_windows();
        let start = probe::memo_start_time();
        let classes: Vec<(isize, &str)> = winlist::uia_candidate_windows(&raws, target, &start)
            .into_iter()
            .rev()
            .filter(|w| only.is_none_or(|h| h == w.hwnd))
            .map(|w| (w.hwnd, w.class.as_str()))
            .collect();
        for hwnd in winlist::ax_windows(&classes) {
            // A Store app is read from its CoreWindow: the frame around it
            // belongs to the frame host, and to_ax drops other processes' nodes.
            let (pid, root) = probe::owner_of(probe::hwnd(hwnd));
            if pid != target.pid {
                continue; // changed owner between the list and the read
            }
            // SAFETY: a window of the target, checked just above.
            let root = match unsafe { self.uia.ElementFromHandleBuildCache(probe::hwnd(root), &self.cache) } {
                Ok(r) => r,
                Err(_) => continue, // closed between the list and the read
            };
            let mut e = self.read(&root, hwnd, false, 0)?;
            map_rects(&mut e, region, frame);
            self.last.push(e);
        }
        if folder_evidence && let [root] = self.last.as_mut_slice() {
            self.explorer = super::explorer::annotate(root, target.pid);
        }
        let start = probe::memo_start_time();
        Ok(self.last.iter().map(|e| uia::to_ax(e, &start)).collect())
    }

    fn dispatch_uia_act(
        &mut self,
        live: &IUIAutomationElement,
        target: TargetBinding,
        e: &UiaElement,
        act: &UiaAct,
    ) -> Result<&'static str, String> {
        let epoch = monitor::motion_epoch().ok_or("mode_unavailable: stopped")?;
        super::desktop_guard::require_dispatch()?;
        // SAFETY: pattern calls on a live element of the bound target.
        // Record `self.posted_at` immediately before mutating COM actions (`Invoke`/`Toggle`/
        // `Select`/`Expand`/`DoDefaultAction`/`SetValue`) so partial/ambiguous failures report
        // non-zero delivery (`R-RCPT-04`); for `Focus`, set `self.posted_at` only after focus verifies.
        let focus_at = unsafe {
            match act {
                UiaAct::Invoke => {
                    let p = live
                        .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                        .map_err(uia_act_err("stale_target", "uia pattern"))?;
                    super::interrupt::check()?;
                    self.posted_at = Some(Instant::now());
                    p.Invoke().map_err(uia_act_err("press_unverified", "uia act"))?;
                    None
                }
                UiaAct::Toggle => {
                    let p = live
                        .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                        .map_err(uia_act_err("stale_target", "uia pattern"))?;
                    super::interrupt::check()?;
                    self.posted_at = Some(Instant::now());
                    p.Toggle().map_err(uia_act_err("press_unverified", "uia act"))?;
                    None
                }
                UiaAct::Select => {
                    let p = live
                        .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                        .map_err(uia_act_err("stale_target", "uia pattern"))?;
                    super::interrupt::check()?;
                    self.posted_at = Some(Instant::now());
                    p.Select().map_err(uia_act_err("press_unverified", "uia act"))?;
                    None
                }
                UiaAct::Expand => {
                    let p = live
                        .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                        .map_err(uia_act_err("stale_target", "uia pattern"))?;
                    super::interrupt::check()?;
                    self.posted_at = Some(Instant::now());
                    p.Expand().map_err(uia_act_err("press_unverified", "uia act"))?;
                    None
                }
                UiaAct::DefaultAction => {
                    let p = live
                        .GetCurrentPatternAs::<IUIAutomationLegacyIAccessiblePattern>(UIA_LegacyIAccessiblePatternId)
                        .map_err(uia_act_err("stale_target", "uia pattern"))?;
                    super::interrupt::check()?;
                    self.posted_at = Some(Instant::now());
                    p.DoDefaultAction()
                        .map_err(uia_act_err("press_unverified", "uia act"))?;
                    None
                }
                UiaAct::Focus => {
                    super::interrupt::check()?;
                    let at = Instant::now();
                    live.SetFocus().map_err(uia_act_err("ax_focus_failed", "uia focus"))?;
                    Some(at)
                }
                UiaAct::SetValue(v) => {
                    let p = live
                        .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                        .map_err(uia_act_err("stale_target", "uia pattern"))?;
                    let value = BSTR::from(v.as_str());
                    super::interrupt::check()?;
                    self.posted_at = Some(Instant::now());
                    p.SetValue(&value)
                        .map_err(uia_act_err("insertion_unverified", "uia set_value"))?;
                    None
                }
            }
        };
        super::interrupt::check()?;
        if matches!(act, UiaAct::Focus | UiaAct::SetValue(_)) {
            let is_set_value = matches!(act, UiaAct::SetValue(_));
            let unverified_err = if is_set_value {
                "insertion_unverified"
            } else {
                "focus_unverified"
            };
            wait_for_field(|| {
                super::desktop_guard::check_active_session().map_err(|_| "screen_unavailable")?;
                if !field_readback_allowed(epoch, monitor::motion_epoch(), is_set_value) {
                    return Err("stale_context");
                }
                // SAFETY: read only the bound process's existing UIA element.
                unsafe {
                    if live.CurrentProcessId().ok().map(|p| p as u32) != Some(target.pid)
                        || probe::start_time(target.pid) != Some(target.start_time)
                    {
                        return Err(unverified_err);
                    }
                    match act {
                        UiaAct::Focus => Ok(live.CurrentHasKeyboardFocus().is_ok_and(|v| v.as_bool())),
                        UiaAct::SetValue(expected) => {
                            if e.is_password || !is_non_password_chain(&self.uia, live, target.pid) {
                                return Err("insertion_unverified");
                            }
                            let value = live
                                .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                                .and_then(|p| p.CurrentValue())
                                .map_err(|_| "insertion_unverified")?;
                            Ok(value.to_string().replace("\r\n", "\n") == expected.replace("\r\n", "\n"))
                        }
                        _ => unreachable!(),
                    }
                }
            })
            .map_err(|err| {
                if is_set_value && err == "focus_unverified" {
                    "insertion_unverified".to_string()
                } else {
                    err
                }
            })?;
            if let Some(at) = focus_at {
                self.posted_at = Some(at);
            }
        }
        Ok(act.via())
    }
}
impl Accessibility for WinAx {
    fn inspect(
        &mut self,
        binding: Option<TargetBinding>,
        region: [f64; 4],
        frame: [u32; 2],
    ) -> Result<Inspection, String> {
        let front = || unsafe { GetForegroundWindow() }.0 as isize;
        let only = binding.is_none().then(front);
        let candidates = probe::raw_windows();
        let Some(target) = binding.or_else(|| {
            let start = probe::memo_start_time();
            winlist::inspect_foreground_target(&candidates, only?, &start)
        }) else {
            return Ok(Inspection::default());
        };
        if target.pid == std::process::id() {
            return Ok(Inspection::default());
        }
        let rects = |raws: &[winlist::RawWindow]| {
            let start = probe::memo_start_time();
            winlist::uia_candidate_windows(raws, target, &start)
                .into_iter()
                .filter(|w| only.is_none_or(|id| id == w.hwnd) && !winlist::is_shell_window(&w.class))
                .filter_map(|w| {
                    let [x, y, wgt, hgt] = uia::frame_rect(w.rect(), region, frame);
                    let (l, t) = (x.max(0), y.max(0));
                    let width = (x + wgt).min(i64::from(frame[0])) - l;
                    let height = (y + hgt).min(i64::from(frame[1])) - t;
                    (width > 0 && height > 0).then_some((w.hwnd, [l, t, width, height]))
                })
                .collect::<Vec<_>>()
        };
        let before = rects(&candidates);
        if before.is_empty() {
            return Ok(Inspection::default());
        }
        let nodes = self.read_windows(target, region, frame, only, false)?;
        if only.is_some_and(|id| front() != id) || before != rects(&probe::raw_windows()) {
            return Ok(Inspection::default());
        }
        let mut elements = freefall_client_core::privacy::element_table(&nodes, target, frame).0;
        elements.retain_mut(|e| {
            if only.is_some() {
                e.n = None;
                e.value = None;
                e.dialog = None;
                e.id = None;
                e.label = None;
                e.help = None;
                e.ancestor = None;
                e.layer = None;
                // Full-screen hints are read-only. Omit obscured controls and edit contents.
                if matches!(e.role.as_str(), "field" | "combobox") {
                    e.title = None;
                }
                let point = windows::Win32::Foundation::POINT {
                    x: (region[0] + (e.x as f64 + e.w as f64 / 2.) * region[2] / frame[0] as f64).floor() as i32,
                    y: (region[1] + (e.y as f64 + e.h as f64 / 2.) * region[3] / frame[1] as f64).floor() as i32,
                };
                // SAFETY: read-only hit test in physical desktop coordinates.
                let root = unsafe {
                    use windows::Win32::UI::WindowsAndMessaging::{GA_ROOT, GetAncestor, WindowFromPhysicalPoint};
                    GetAncestor(WindowFromPhysicalPoint(point), GA_ROOT)
                };
                if Some(root.0 as isize) != only {
                    return false;
                }
                if !matches!(
                    e.role.as_str(),
                    "button"
                        | "link"
                        | "tab"
                        | "menuitem"
                        | "checkbox"
                        | "radio"
                        | "row"
                        | "cell"
                        | "field"
                        | "combobox"
                ) {
                    return false;
                }
            }
            before
                .iter()
                .any(|(_, [x, y, w, h])| e.x >= *x && e.y >= *y && e.x + e.w <= x + w && e.y + e.h <= y + h)
        });
        Ok(Inspection {
            elements,
            windows: before.into_iter().map(|(_, r)| r).collect(),
        })
    }

    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        self.read_windows(target, region, frame, None, true)
    }

    fn open_folder(&mut self, target: TargetBinding, element: &AxElement) -> Result<&'static str, String> {
        self.posted_at = None;
        let start = probe::memo_start_time();
        let found = uia::locate(&self.last, element, &start, target).ok_or("stale_target")?;
        if !self.explorer
            || found.class_name != "UIItem"
            || !found.is_enabled
            || !found.automation_id.starts_with("explorer-child-")
        {
            return Err("stale_target".into());
        }
        let live = self.store.get(found.handle).ok_or("stale_target")?;
        let epoch = monitor::motion_epoch().ok_or("mode_unavailable: stopped")?;
        // SAFETY: the re-read row belongs to this bound Explorer instance.
        unsafe {
            let invoke = live
                .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                .map_err(|_| "stale_target")?;
            if live.CurrentName().map_err(|_| "stale_target")? != found.name
                || live.CurrentProcessId().map_err(|_| "stale_target")? as u32 != target.pid
                || monitor::motion_epoch() != Some(epoch)
            {
                return Err("stale_target".into());
            }
            super::interrupt::check()?;
            let posted_at = Instant::now();
            invoke.Invoke().map_err(|_| "press_unverified")?;
            super::interrupt::check()?;
            self.posted_at = Some(posted_at);
        }
        Ok("ax-press")
    }

    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        self.posted_at = None;
        let start = probe::memo_start_time();
        let found = uia::locate_in_window(&self.last, element, &start, target)
            .ok_or("stale_target")?
            .clone();
        let live = self.store.get(found.handle).ok_or("stale_target")?.clone();
        let mut e = found;
        e.patterns = Self::patterns(&live);
        // The current text, to append to (never read for a password field:
        // plan_act refuses those before anything is read or written).
        let current = if matches!(action, AxAction::Insert(_)) && !e.is_password {
            // SAFETY: ValuePattern on a live, non-password element of the target.
            unsafe {
                let p = live
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .ok();
                if let Some(p) = &p
                    && p.CurrentIsReadOnly().map(|b| b.as_bool()).unwrap_or(true)
                {
                    return Err("bad_command: the field is read-only".into());
                }
                p.and_then(|p| p.CurrentValue().ok()).map(|v| v.to_string())
            }
        } else {
            None
        };
        let act = uia::plan_act(&e, action, current.as_deref(), self.background)?;
        self.dispatch_uia_act(&live, target, &e, &act)
    }

    fn supports_visible_controls(&self) -> bool {
        !self.background
    }

    fn visible_controls(&mut self, region: [f64; 4], frame: [u32; 2]) -> Result<Option<VisibleControlsTable>, String> {
        if self.background || frame[0] == 0 || frame[1] == 0 || region[2] <= 0.0 || region[3] <= 0.0 {
            return Ok(None);
        }
        let _dpi = PhysicalDpi::enter()?;
        let started = Instant::now();
        let budget = Duration::from_millis(320);
        // SAFETY: read-only foreground window query normalized to top-level GA_ROOT.
        let fg = normalize_root_hwnd(unsafe { GetForegroundWindow() });
        if fg.0.is_null() || !super::input::on_selected_display_for(fg, None, self.display_spec.as_deref()) {
            return Ok(None);
        }
        let fg_id = fg.0 as isize;
        let candidates = probe::raw_windows();
        let start = probe::memo_start_time();
        let Some(target) = winlist::inspect_foreground_target(&candidates, fg_id, &start) else {
            return Ok(None);
        };
        if is_own_process(probe::pid_of(fg)) || is_own_process(target.pid) {
            return Ok(None);
        }
        let nodes = self.read_windows(target, region, frame, Some(fg_id), false)?;
        if self.store.len() >= MAX_NODES
            || started.elapsed() >= budget
            || (normalize_root_hwnd(unsafe { GetForegroundWindow() }).0 as isize) != fg_id
        {
            return Ok(None);
        }
        let (raw_table, truncated) = freefall_client_core::privacy::element_table(&nodes, target, frame);
        if truncated || raw_table.is_empty() {
            return Ok(None);
        }
        let prev = self
            .visible_snapshot
            .as_ref()
            .filter(|s| s.target == target && s.hwnd == fg_id);
        let read_start = probe::memo_start_time();
        let mut used_refs: HashSet<String> = HashSet::new();
        let mut entries = Vec::new();
        for raw in raw_table {
            if started.elapsed() >= budget {
                return Ok(None);
            }
            if uia::visible_control_label(&raw, "probe").is_none() {
                continue;
            }
            let Some(found) = uia::locate_in_window(&self.last, &raw, &read_start, target) else {
                continue;
            };
            let Some(live) = self.store.get(found.handle) else {
                continue;
            };
            let pt = POINT {
                x: (region[0] + (raw.x as f64 + raw.w as f64 / 2.0) * region[2] / frame[0] as f64).floor() as i32,
                y: (region[1] + (raw.y as f64 + raw.h as f64 / 2.0) * region[3] / frame[1] as f64).floor() as i32,
            };
            // SAFETY: read-only physical point hit-test against window hierarchy and UIA element identity.
            let root = unsafe { GetAncestor(WindowFromPhysicalPoint(pt), GA_ROOT) };
            if (root.0 as isize) != fg_id
                || !super::input::on_selected_display_for(fg, Some(pt), self.display_spec.as_deref())
            {
                continue;
            }
            if !unsafe { is_visible_element_at(&self.uia, live, pt, target.pid) } {
                continue;
            }
            let prior_ref = prev.and_then(|s| {
                s.entries.iter().find_map(|prior| {
                    let same = prior.raw.role == raw.role
                        && prior.raw.title == raw.title
                        && prior.raw.id == raw.id
                        && prior.raw.window == raw.window
                        && [prior.raw.x, prior.raw.y, prior.raw.w, prior.raw.h]
                            .into_iter()
                            .zip([raw.x, raw.y, raw.w, raw.h])
                            .all(|(a, b)| a.abs_diff(b) <= 1);
                    if !same {
                        return None;
                    }
                    let candidate = prior.labeled.id.as_deref()?.split('|').next()?;
                    (!candidate.is_empty() && !used_refs.contains(candidate)).then(|| candidate.to_owned())
                })
            });
            let ref_uuid = match prior_ref {
                Some(existing) => existing,
                None => {
                    let mut minted = random_short_id()?;
                    while used_refs.contains(&minted) {
                        minted = random_short_id()?;
                    }
                    minted
                }
            };
            used_refs.insert(ref_uuid.clone());
            let Some(mut labeled) = uia::visible_control_label(&raw, &ref_uuid) else {
                continue;
            };
            let next_n = (entries.len() + 1) as u32;
            labeled.n = Some(next_n);
            entries.push(VisibleEntry { raw, labeled });
        }
        if entries.is_empty() {
            return Ok(None);
        }
        let token = format!("ui_{}", random_short_id()?);
        let elements = entries.iter().map(|e| e.labeled.clone()).collect();
        self.visible_snapshot = Some(VisibleSnapshot {
            token: token.clone(),
            target,
            hwnd: fg_id,
            region,
            frame,
            created: Instant::now(),
            roots: self.last.clone(),
            store: self.store.clone(),
            entries,
        });
        Ok(Some(VisibleControlsTable { token, elements }))
    }

    fn visible_control_center(&self, table: &str, n: u32) -> Option<(i64, i64)> {
        let snap = self.visible_snapshot.as_ref().filter(|s| s.token == table)?;
        let entry = snap.entries.iter().find(|e| e.labeled.n == Some(n))?;
        Some((entry.raw.x + entry.raw.w / 2, entry.raw.y + entry.raw.h / 2))
    }

    fn visible_control_row(&self, table: &str, n: u32) -> Option<AxElement> {
        let snap = self.visible_snapshot.as_ref().filter(|s| s.token == table)?;
        let entry = snap.entries.iter().find(|e| e.labeled.n == Some(n))?;
        Some(entry.raw.clone())
    }

    fn act_visible_control(
        &mut self,
        table: &str,
        n: u32,
        action: &AxAction,
        ax_only: bool,
    ) -> Result<VisibleControlOutcome, String> {
        self.posted_at = None;
        let _dpi = PhysicalDpi::enter()?;
        let (target, hwnd, region, frame, raw, found_opt, live_opt) = {
            let snap = self
                .visible_snapshot
                .as_ref()
                .filter(|s| s.token == table && s.created.elapsed() <= Duration::from_secs(60))
                .ok_or("stale_target")?;
            let entry = snap
                .entries
                .iter()
                .find(|e| e.labeled.n == Some(n))
                .ok_or("stale_target")?;
            let start = probe::memo_start_time();
            let found = uia::locate_in_window(&snap.roots, &entry.raw, &start, snap.target).cloned();
            let live = found.as_ref().and_then(|f| snap.store.get(f.handle)).cloned();
            (
                snap.target,
                snap.hwnd,
                snap.region,
                snap.frame,
                entry.raw.clone(),
                found,
                live,
            )
        };
        let fg_root = normalize_root_hwnd(unsafe { GetForegroundWindow() });
        if (fg_root.0 as isize) != hwnd
            || probe::start_time(target.pid) != Some(target.start_time)
            || is_own_process(probe::pid_of(fg_root))
            || is_own_process(target.pid)
        {
            return Err("stale_target".into());
        }
        let mut e = found_opt.ok_or("stale_target")?;
        let live = live_opt.ok_or("stale_target")?;
        // SAFETY: read-only window & UIA properties re-verification before action.
        unsafe {
            if live.CurrentProcessId().ok().map(|p| p as u32) != Some(target.pid)
                || live.CurrentControlType().ok().map(|c| c.0) != Some(e.control_type)
                || !is_non_password_chain(&self.uia, &live, target.pid)
            {
                return Err("stale_target".into());
            }
            let live_name = live.CurrentName().map(|s| s.to_string()).unwrap_or_default();
            if live_name != e.name {
                return Err("stale_target".into());
            }
            let rect = live.CurrentBoundingRectangle().map_err(|_| "stale_target")?;
            if rect.right <= rect.left || rect.bottom <= rect.top {
                return Err("stale_target".into());
            }
            let live_center = POINT {
                x: rect.left + (rect.right - rect.left) / 2,
                y: rect.top + (rect.bottom - rect.top) / 2,
            };
            if !super::input::on_selected_display_for(fg_root, Some(live_center), self.display_spec.as_deref()) {
                return Err("off_target_window".into());
            }
            let root_at_center = GetAncestor(WindowFromPhysicalPoint(live_center), GA_ROOT);
            if (root_at_center.0 as isize) != hwnd || !is_visible_element_at(&self.uia, &live, live_center, target.pid)
            {
                return Err("stale_target".into());
            }
            let mapped = uia::frame_rect(
                [
                    rect.left as f64,
                    rect.top as f64,
                    (rect.right - rect.left) as f64,
                    (rect.bottom - rect.top) as f64,
                ],
                region,
                frame,
            );
            if mapped
                .into_iter()
                .zip([raw.x, raw.y, raw.w, raw.h])
                .any(|(a, b)| a.abs_diff(b) > 2)
            {
                return Err("stale_target".into());
            }
            let enabled = live.CurrentIsEnabled().is_ok_and(|b| b.as_bool());
            if !enabled && !matches!(action, AxAction::Focus) {
                return Err("element_disabled".into());
            }
            e.is_enabled = enabled;
        }
        e.patterns = Self::patterns(&live);
        let fallback_center = || VisibleControlOutcome::FallbackCenter {
            frame_x: raw.x + raw.w / 2,
            frame_y: raw.y + raw.h / 2,
        };
        let fallback_or_ax_only = || {
            if ax_only {
                Err("ax_focus_failed".into())
            } else {
                Ok(fallback_center())
            }
        };
        if let AxAction::Insert(text) = action {
            if e.is_password {
                return Err("bad_command: secure text fields are never read or typed by element".into());
            }
            let role = uia::role(e.control_type);
            // SAFETY: live non-password element verified against `target.pid` and `hwnd` above.
            return unsafe {
                let Ok(vp) = live.GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId) else {
                    return fallback_or_ax_only();
                };
                if vp.CurrentIsReadOnly().map(|b| b.as_bool()).unwrap_or(true) {
                    return fallback_or_ax_only();
                }
                let Ok(raw_before) = vp.CurrentValue() else {
                    return fallback_or_ax_only();
                };
                let before = raw_before.to_string();
                if let Some(snap_before) = &e.value
                    && *snap_before != uia::clip_value(&before)
                {
                    return Err("stale_target".into());
                }
                let before_utf16_len = before.encode_utf16().count();
                let is_web_dom = is_web_dom_element(&self.uia, &live, target.pid);
                let caret_ok = (role != "combobox" && before_utf16_len == 0)
                    || (live.CurrentHasKeyboardFocus().is_ok_and(|f| f.as_bool()) && is_collapsed_caret_at_end(&live));
                if !uia::allows_drive_value_insert(
                    role,
                    text,
                    before_utf16_len,
                    DRIVE_TYPE_MAX_AX_CHARS,
                    is_web_dom,
                    caret_ok,
                ) {
                    return fallback_or_ax_only();
                }
                let next_val = if before.is_empty() {
                    text.clone()
                } else {
                    format!("{before}{text}")
                };
                let epoch = monitor::motion_epoch().ok_or("mode_unavailable: stopped")?;
                super::desktop_guard::require_dispatch()?;
                super::interrupt::check()?;
                if normalize_root_hwnd(GetForegroundWindow()) != fg_root
                    || probe::start_time(target.pid) != Some(target.start_time)
                {
                    return Err("stale_target".into());
                }
                let bstr = BSTR::from(next_val.as_str());
                let at = Instant::now();
                if vp.SetValue(&bstr).is_err() {
                    if vp.CurrentValue().ok().map(|v| v.to_string()).as_deref() == Some(before.as_str()) {
                        return fallback_or_ax_only();
                    }
                    self.posted_at = Some(at);
                    return Err("insertion_unverified".into());
                }
                self.posted_at = Some(at);
                let verified = wait_for_field(|| {
                    super::desktop_guard::check_active_session().map_err(|_| "screen_unavailable")?;
                    if !field_readback_allowed(epoch, monitor::motion_epoch(), true) {
                        return Err("stale_context");
                    }
                    if live.CurrentProcessId().ok().map(|p| p as u32) != Some(target.pid)
                        || probe::start_time(target.pid) != Some(target.start_time)
                        || !is_non_password_chain(&self.uia, &live, target.pid)
                    {
                        return Err("insertion_unverified");
                    }
                    let after = vp.CurrentValue().map_err(|_| "insertion_unverified")?.to_string();
                    Ok(text_insertion_verified(text, &before, &after))
                });
                match verified {
                    Ok(()) => Ok(VisibleControlOutcome::Dispatched("ax-value")),
                    Err(err) if err == "focus_unverified" => Err("insertion_unverified".into()),
                    Err(err) => Err(err),
                }
            };
        }
        match uia::plan_act(&e, action, None, false) {
            Ok(act) => match self.dispatch_uia_act(&live, target, &e, &act) {
                Ok(via) => Ok(VisibleControlOutcome::Dispatched(via)),
                Err(err)
                    if matches!(act, UiaAct::Focus)
                        && self.posted_at.is_none()
                        && (err.starts_with("ax_focus_failed") || err == "focus_unverified") =>
                {
                    fallback_or_ax_only()
                }
                Err(err) => Err(err),
            },
            Err(err) if err.starts_with("stale_target") => Err(err),
            Err(_) => fallback_or_ax_only(),
        }
    }

    fn try_point_press(
        &mut self,
        x: f64,
        y: f64,
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<Option<&'static str>, String> {
        self.posted_at = None;
        if mode != Mode::Drive || target.is_some() {
            return Ok(None);
        }
        let _dpi = PhysicalDpi::enter()?;
        let point = POINT {
            x: x.floor() as i32,
            y: y.floor() as i32,
        };
        // SAFETY: read-only hit test in physical coordinates.
        let hit_hwnd = unsafe { WindowFromPhysicalPoint(point) };
        let root = unsafe { GetAncestor(hit_hwnd, GA_ROOT) };
        if root.0.is_null() || !unsafe { IsWindowVisible(hit_hwnd) }.as_bool() {
            return Ok(None);
        }
        let root_pid = probe::pid_of(root);
        let (owner_pid, _) = probe::owner_of(root);
        if is_own_process(root_pid) || is_own_process(owner_pid) {
            return Err("off_target_window".into());
        }
        if !super::input::on_selected_display_for(root, Some(point), self.display_spec.as_deref()) {
            return Err("off_target_window".into());
        }
        let Some(owner_start) = probe::start_time(owner_pid) else {
            return Ok(None);
        };
        let allow_frame_host_chrome = hit_hwnd == root && root_pid != owner_pid;
        let epoch = monitor::motion_epoch().ok_or("mode_unavailable: stopped")?;
        // SAFETY: thread-local UIA queries on the shared display window under `point`.
        unsafe {
            let resolve_candidate =
                |uia: &IUIAutomation| -> Option<(IUIAutomationElement, IUIAutomationElement, UiaAct)> {
                    let mut el = uia.ElementFromPoint(point).ok()?;
                    let leaf = el.clone();
                    for depth in 0..4 {
                        let el_pid = el.CurrentProcessId().ok().map(|p| p as u32)?;
                        if el_pid != owner_pid && !(allow_frame_host_chrome && el_pid == root_pid) {
                            return None;
                        }
                        let is_pw = el.CurrentIsPassword().map(|b| b.as_bool()).unwrap_or(true);
                        if is_pw {
                            return None;
                        }
                        let kind = el.CurrentControlType().ok()?.0;
                        let role = uia::role(kind);
                        let mut cached_patterns: Option<Patterns> = None;
                        let is_wrapper = if matches!(role, "text" | "image") {
                            true
                        } else if matches!(kind, uia::control::CUSTOM | uia::control::GROUP | uia::control::PANE) {
                            let p = Self::patterns(&el);
                            cached_patterns = Some(p);
                            uia::is_passive_press_wrapper(kind, role, p)
                        } else {
                            false
                        };
                        if depth < 3 && is_wrapper {
                            el = uia.ControlViewWalker().and_then(|w| w.GetParentElement(&el)).ok()?;
                            continue;
                        }
                        let rect = el.CurrentBoundingRectangle().ok()?;
                        if !(rect.left..rect.right).contains(&point.x) || !(rect.top..rect.bottom).contains(&point.y) {
                            return None;
                        }
                        let enabled = el.CurrentIsEnabled().is_ok_and(|b| b.as_bool());
                        let patterns = cached_patterns.unwrap_or_else(|| Self::patterns(&el));
                        let act = uia::plan_point_press(role, enabled, false, patterns, true).ok()??;
                        return Some((leaf, el, act));
                    }
                    None
                };

            let Some((mut leaf, mut el, mut act)) = resolve_candidate(&self.uia) else {
                // R-ERR-05: no pressable native control (or disabled/password/text field) -> fall back to physical mouse.
                return Ok(None);
            };

            super::desktop_guard::require_dispatch()?;
            super::interrupt::check()?;

            if normalize_root_hwnd(GetForegroundWindow()) != root {
                let _ = SetForegroundWindow(root);
                let activate_deadline = Instant::now() + Duration::from_millis(200);
                while normalize_root_hwnd(GetForegroundWindow()) != root && Instant::now() < activate_deadline {
                    super::interrupt::check()?;
                    if monitor::motion_epoch() != Some(epoch) {
                        return Err("stale_context".into());
                    }
                    super::interrupt::pause(Duration::from_millis(15));
                }
                super::desktop_guard::require_dispatch()?;
                super::interrupt::check()?;
                if monitor::motion_epoch() != Some(epoch) {
                    return Err("stale_context".into());
                }
                if GetAncestor(WindowFromPhysicalPoint(point), GA_ROOT) != root
                    || probe::start_time(owner_pid) != Some(owner_start)
                {
                    return Err("stale_target".into());
                }
                if normalize_root_hwnd(GetForegroundWindow()) != root {
                    // OS foreground lock prevented SetForegroundWindow; fall back to physical mouse
                    // ONLY if the exact same UIA leaf still sits under `point`.
                    let unchanged = self
                        .uia
                        .ElementFromPoint(point)
                        .and_then(|now| self.uia.CompareElements(&leaf, &now))
                        .is_ok_and(|v| v.as_bool());
                    return if unchanged {
                        Ok(None)
                    } else {
                        Err("stale_target".into())
                    };
                }
                let Some((refreshed_leaf, refreshed_el, refreshed_act)) = resolve_candidate(&self.uia) else {
                    return Err("stale_target".into());
                };
                if !self
                    .uia
                    .CompareElements(&el, &refreshed_el)
                    .is_ok_and(|same| same.as_bool())
                {
                    return Err("stale_target".into());
                }
                leaf = refreshed_leaf;
                el = refreshed_el;
                act = refreshed_act;
            }

            let attempt = try_invoke_press_act(&el, &act, || {
                if monitor::motion_epoch() != Some(epoch) {
                    return Err("stale_context".into());
                }
                let r = el.CurrentBoundingRectangle().map_err(|_| "stale_target")?;
                if GetAncestor(WindowFromPhysicalPoint(point), GA_ROOT) != root
                    || probe::start_time(owner_pid) != Some(owner_start)
                    || !(r.left..r.right).contains(&point.x)
                    || !(r.top..r.bottom).contains(&point.y)
                    || !self
                        .uia
                        .ElementFromPoint(point)
                        .and_then(|now| self.uia.CompareElements(&leaf, &now))
                        .is_ok_and(|v| v.as_bool())
                {
                    return Err("stale_target".into());
                }
                Ok(())
            })?;
            match attempt {
                PressAttempt::Unsupported => Ok(None),
                PressAttempt::Dispatched(at) => {
                    self.posted_at = Some(at);
                    super::interrupt::check()?;
                    Ok(Some("ax-press"))
                }
                PressAttempt::AmbiguousFailure(at) => {
                    self.posted_at = Some(at);
                    Err("press_unverified".into())
                }
            }
        }
    }

    fn try_focused_insert(
        &mut self,
        text: &str,
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<Option<&'static str>, String> {
        self.posted_at = None;
        if mode != Mode::Drive
            || target.is_some()
            || text.is_empty()
            || text.chars().any(|c| matches!(c, '\n' | '\r' | '\t'))
        {
            return Ok(None);
        }
        let _dpi = PhysicalDpi::enter()?;
        // SAFETY: read-only foreground window and focused UIA element inspection before optional ValuePattern write.
        unsafe {
            let fg_root = normalize_root_hwnd(GetForegroundWindow());
            if fg_root.0.is_null() {
                return Ok(None);
            }
            let root_pid = probe::pid_of(fg_root);
            let (owner_pid, _) = probe::owner_of(fg_root);
            if is_own_process(root_pid) || is_own_process(owner_pid) {
                return Err("off_target_window".into());
            }
            if !super::input::on_selected_display_for(fg_root, None, self.display_spec.as_deref()) {
                return Err("off_target_window".into());
            }
            let Some(owner_start) = probe::start_time(owner_pid) else {
                return Ok(None);
            };
            let Ok(focused) = self.uia.GetFocusedElement() else {
                return Ok(None);
            };
            if focused.CurrentProcessId().ok().map(|p| p as u32) != Some(owner_pid)
                || !focused.CurrentIsEnabled().is_ok_and(|en| en.as_bool())
                || !is_non_password_chain(&self.uia, &focused, owner_pid)
            {
                return Ok(None);
            }
            let Ok(kind) = focused.CurrentControlType() else {
                return Ok(None);
            };
            let role = uia::role(kind.0);
            if !matches!(role, "field" | "combobox") {
                return Ok(None);
            }
            let Ok(vp) = focused.GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId) else {
                return Ok(None);
            };
            if vp.CurrentIsReadOnly().map(|b| b.as_bool()).unwrap_or(true) {
                return Ok(None);
            }
            let Ok(raw_before) = vp.CurrentValue() else {
                return Ok(None);
            };
            let before = raw_before.to_string();
            let before_utf16_len = before.encode_utf16().count();
            let is_web_dom = is_web_dom_element(&self.uia, &focused, owner_pid);
            // ValuePattern.SetValue replaces the entire string and can bypass DOM JS handlers;
            // exclude Web DOM inputs, require TextPattern for ComboBoxes (rejecting non-editable
            // dropdown ComboBoxes), and require collapsed caret at end for non-empty fields.
            let caret_ok = (role != "combobox" && before_utf16_len == 0) || is_collapsed_caret_at_end(&focused);
            if !uia::allows_drive_value_insert(
                role,
                text,
                before_utf16_len,
                DRIVE_TYPE_MAX_AX_CHARS,
                is_web_dom,
                caret_ok,
            ) {
                return Ok(None);
            }
            let next_val = if before.is_empty() {
                text.to_string()
            } else {
                format!("{before}{text}")
            };
            let epoch = monitor::motion_epoch().ok_or("mode_unavailable: stopped")?;
            super::desktop_guard::require_dispatch()?;
            super::interrupt::check()?;
            if normalize_root_hwnd(GetForegroundWindow()) != fg_root
                || probe::start_time(owner_pid) != Some(owner_start)
                || !focused.CurrentHasKeyboardFocus().is_ok_and(|f| f.as_bool())
            {
                return Ok(None);
            }
            let bstr = BSTR::from(next_val.as_str());
            let at = Instant::now();
            if vp.SetValue(&bstr).is_err() {
                if vp.CurrentValue().ok().map(|v| v.to_string()).as_deref() == Some(before.as_str()) {
                    return Ok(None);
                }
                self.posted_at = Some(at);
                return Err("insertion_unverified".into());
            }
            self.posted_at = Some(at);
            let verified = wait_for_field(|| {
                super::desktop_guard::check_active_session().map_err(|_| "screen_unavailable")?;
                if !field_readback_allowed(epoch, monitor::motion_epoch(), true) {
                    return Err("stale_context");
                }
                if focused.CurrentProcessId().ok().map(|p| p as u32) != Some(owner_pid)
                    || probe::start_time(owner_pid) != Some(owner_start)
                    || !is_non_password_chain(&self.uia, &focused, owner_pid)
                {
                    return Err("insertion_unverified");
                }
                let after = vp.CurrentValue().map_err(|_| "insertion_unverified")?.to_string();
                Ok(text_insertion_verified(text, &before, &after))
            });
            match verified {
                Ok(()) => Ok(Some("ax-value")),
                Err(e) if e == "focus_unverified" => Err("insertion_unverified".into()),
                Err(e) => Err(e),
            }
        }
    }

    fn take_posted_at(&mut self) -> Option<Instant> {
        self.posted_at.take()
    }

    fn review_point(
        &mut self,
        x: f64,
        y: f64,
        target: Option<TargetBinding>,
    ) -> freefall_client_core::ax_guard::AxReadOutcome {
        self.risk_probe.review_point(x, y, target)
    }

    fn review_point_with_budget(
        &mut self,
        x: f64,
        y: f64,
        target: Option<TargetBinding>,
        budget_ms: u64,
    ) -> freefall_client_core::ax_guard::AxReadOutcome {
        self.risk_probe.review_point_with_budget(x, y, target, budget_ms)
    }

    fn review_focused(&mut self, target: Option<TargetBinding>) -> freefall_client_core::ax_guard::AxReadOutcome {
        self.risk_probe.review_focused(target)
    }

    fn review_focused_with_budget(
        &mut self,
        target: Option<TargetBinding>,
        budget_ms: u64,
    ) -> freefall_client_core::ax_guard::AxReadOutcome {
        self.risk_probe.review_focused_with_budget(target, budget_ms)
    }
}

/// Only an unmodified left click may use this fast path. No second dispatch after a pattern call.
pub(super) fn background_press(
    point: windows::Win32::Foundation::POINT,
    target: TargetBinding,
    still_hit: impl Fn() -> bool,
    posted_at_out: &mut Option<Instant>,
    posted_via_out: &mut Option<&'static str>,
) -> Result<Option<(&'static str, Instant)>, String> {
    let epoch = monitor::motion_epoch().ok_or("mode_unavailable: stopped")?;
    // SAFETY: initialized on the input thread. The element and walker never leave this apartment.
    unsafe {
        let Ok(client): Result<IUIAutomation, _> = CoCreateInstance(&CUIAutomation8, None, CLSCTX_INPROC_SERVER) else {
            return Ok(None);
        };
        if let Ok(options) = client.cast::<IUIAutomation2>() {
            let _ = options.SetAutoSetFocus(false);
        }
        let Ok(mut el) = client.ElementFromPoint(point) else {
            return Ok(None);
        };
        let leaf = el.clone();
        for depth in 0..4 {
            if el.CurrentProcessId().ok().map(|x| x as u32) != Some(target.pid) {
                uia::background_pid_mismatch_outcome(depth).map_err(str::to_owned)?;
                return Ok(None);
            }
            let is_pw = el.CurrentIsPassword().map(|b| b.as_bool()).unwrap_or(true);
            if is_pw {
                return Err("secure_target".into());
            }
            let Ok(kind) = el.CurrentControlType() else {
                return Ok(None);
            };
            let role = uia::role(kind.0);
            let mut cached_patterns: Option<Patterns> = None;
            let is_wrapper = if matches!(role, "text" | "image") {
                true
            } else if matches!(kind.0, uia::control::CUSTOM | uia::control::GROUP | uia::control::PANE) {
                let p = WinAx::patterns(&el);
                cached_patterns = Some(p);
                uia::is_passive_press_wrapper(kind.0, role, p)
            } else {
                false
            };
            if depth < 3 && is_wrapper {
                let Ok(parent) = client.ControlViewWalker().and_then(|w| w.GetParentElement(&el)) else {
                    return Ok(None);
                };
                el = parent;
                continue;
            }
            let Ok(rect) = el.CurrentBoundingRectangle() else {
                return Ok(None);
            };
            if !(rect.left..rect.right).contains(&point.x) || !(rect.top..rect.bottom).contains(&point.y) {
                return Ok(None);
            }
            let enabled = el.CurrentIsEnabled().is_ok_and(|b| b.as_bool());
            let patterns = cached_patterns.unwrap_or_else(|| WinAx::patterns(&el));
            let Some(act) = uia::plan_point_press(role, enabled, false, patterns, false).map_err(str::to_owned)?
            else {
                return Ok(None);
            };
            let verify = || -> Result<(), String> {
                let r = el.CurrentBoundingRectangle().map_err(|_| "stale_target")?;
                if monitor::motion_epoch() != Some(epoch)
                    || !still_hit()
                    || !(r.left..r.right).contains(&point.x)
                    || !(r.top..r.bottom).contains(&point.y)
                    || !client
                        .ElementFromPoint(point)
                        .and_then(|now| client.CompareElements(&leaf, &now))
                        .is_ok_and(|v| v.as_bool())
                {
                    return Err("stale_target".into());
                }
                Ok(())
            };
            return match try_invoke_press_act(&el, &act, verify)? {
                PressAttempt::Unsupported => Ok(None),
                PressAttempt::Dispatched(posted_at) => {
                    *posted_at_out = Some(posted_at);
                    *posted_via_out = Some("ax-press");
                    super::interrupt::check()?;
                    Ok(Some(("ax-press", posted_at)))
                }
                PressAttempt::AmbiguousFailure(posted_at) => {
                    *posted_at_out = Some(posted_at);
                    *posted_via_out = Some("ax-press");
                    Err("press_unverified".into())
                }
            };
        }
    }
    Ok(None)
}

// SetValue already returned. A pointer move doesn't invalidate the value
// on this bound element. Verify it without reposting. The session still
// receives every pointer event for takeover before the next action.
fn field_readback_allowed(before: (u64, u64), now: Option<(u64, u64)>, verifying_value: bool) -> bool {
    now.is_some_and(|current| current == before || (verifying_value && current.0 == before.0))
}

fn wait_for_field(mut read: impl FnMut() -> Result<bool, &'static str>) -> Result<(), String> {
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(300);
    loop {
        super::interrupt::check()?;
        let ready = read()?;
        super::interrupt::check()?;
        if ready {
            return Ok(());
        }
        if std::time::Instant::now() >= deadline {
            return Err("focus_unverified".into());
        }
        super::interrupt::pause(std::time::Duration::from_millis(10));
    }
}

#[cfg(test)]
mod tests {
    use super::{IUIAutomation2, Interface, WinAx, wait_for_field};

    #[test]
    fn stop_during_uia_read_prevents_another_call() {
        let input = crate::win::interrupt::InputRun::default();
        let worker = input.clone();
        let (entered, wait) = std::sync::mpsc::channel();
        let (resume, blocked) = std::sync::mpsc::channel();
        let join = std::thread::spawn(move || {
            worker.scoped(|| {
                let mut calls = 0;
                let result = wait_for_field(|| {
                    calls += 1;
                    entered.send(()).unwrap();
                    blocked.recv_timeout(std::time::Duration::from_secs(5)).unwrap();
                    Ok(true) // even a late success cannot authorize a follow-up
                });
                assert!(result.is_err());
                assert_eq!(calls, 1);
                assert!(crate::win::interrupt::check().is_err());
            })
        });
        wait.recv_timeout(std::time::Duration::from_secs(5)).unwrap();
        let now = std::time::Instant::now();
        input.token.stop();
        assert!(input.token.stopped());
        let fence = now.elapsed();
        resume.send(()).unwrap();
        join.join().unwrap();
        eprintln!("mock UIA fence={fence:?} return={:?}", now.elapsed());
    }

    #[test]
    fn applied_value_can_be_verified_after_pointer_motion_but_not_after_stop() {
        use super::field_readback_allowed;
        let before = (12, 30);
        assert!(field_readback_allowed(before, Some(before), true));
        assert!(field_readback_allowed(before, Some((12, 31)), true));
        assert!(!field_readback_allowed(before, Some((12, 31)), false));
        assert!(!field_readback_allowed(before, Some((13, 30)), true));
        assert!(!field_readback_allowed(before, None, true));
    }

    #[test]
    fn read_until_ready_without_reposting() {
        let mut reads = 0;
        wait_for_field(|| {
            reads += 1;
            Ok(reads >= 2)
        })
        .unwrap();
        assert_eq!(reads, 2);
        assert_eq!(wait_for_field(|| Err("stopped")).unwrap_err(), "stopped");
        assert_eq!(wait_for_field(|| Ok(false)).unwrap_err(), "focus_unverified");
    }

    #[test]
    fn background_disables_automatic_focus_before_pattern_actions() {
        let _apartment = crate::win::initialize_com().unwrap();
        let ax = WinAx::new(true).unwrap();
        let client = ax.uia.cast::<IUIAutomation2>().unwrap();
        // SAFETY: the COM apartment outlives both interfaces. No elements are queried.
        let automatic = unsafe { client.AutoSetFocus() }.unwrap();
        assert!(!automatic.as_bool());
    }
}

#[cfg(test)]
#[test]
#[ignore = "opens dedicated empty directories in Windows Explorer"]
fn explorer_transition() {
    use std::{thread::sleep, time::Duration};
    let _com = super::init().unwrap();
    let mut ax = WinAx::new(false).unwrap();
    let unique = format!("StarDiveValidation{}", std::process::id());
    let dir = std::env::temp_dir().join(&unique);
    std::fs::create_dir(&dir).unwrap();
    std::fs::create_dir(dir.join("ProofFolder")).unwrap();
    std::process::Command::new("explorer.exe")
        .arg(&dir)
        .spawn()
        .unwrap()
        .wait()
        .unwrap();
    let find = || {
        probe::windows().into_iter().find(|(h, w)| {
            w.on_screen && probe::class_name(probe::hwnd(*h)) == "CabinetWClass" && probe::title(*h).contains(&unique)
        })
    };
    let (h, w) = (0..50)
        .find_map(|_| {
            sleep(Duration::from_millis(100));
            find()
        })
        .unwrap();
    sleep(Duration::from_millis(1100));
    ax.read_windows(w.owner, [0., 0., 3000., 2000.], [3000, 2000], Some(h), true)
        .unwrap();
    let elements = |ax: &WinAx| {
        let nodes = vec![uia::to_ax(&ax.last[0], &probe::memo_start_time())];
        freefall_client_core::privacy::element_table(&nodes, w.owner, [3000, 2000]).0
    };
    let before = elements(&ax);
    assert!(ax.explorer);
    let child = before
        .iter()
        .find(|e| e.title.as_deref() == Some("ProofFolder") && e.role == "row")
        .unwrap();
    let key = child.id.as_ref().unwrap().strip_prefix("explorer-child-").unwrap();
    let header = format!("explorer-dir-{key}");
    assert_eq!(ax.open_folder(w.owner, child).unwrap(), "ax-press");
    for _ in 0..25 {
        sleep(Duration::from_millis(120));
        ax.read_windows(w.owner, [0., 0., 3000., 2000.], [3000, 2000], Some(h), true)
            .unwrap();
        if elements(&ax)
            .iter()
            .any(|e| e.id.as_ref() == Some(&header) && e.title.as_deref() == Some("ProofFolder"))
        {
            assert!(ax.open_folder(w.owner, child).is_err());
            println!("new directory identity confirmed, original row no longer actionable");
            // SAFETY: close only the newly created, verified Explorer fixture.
            if probe::title(h).contains("ProofFolder") {
                unsafe {
                    windows::Win32::UI::WindowsAndMessaging::PostMessageW(
                        Some(probe::hwnd(h)),
                        windows::Win32::UI::WindowsAndMessaging::WM_CLOSE,
                        Default::default(),
                        Default::default(),
                    )
                    .unwrap();
                }
            }
            sleep(Duration::from_millis(300));
            std::fs::remove_dir(dir.join("ProofFolder")).unwrap();
            std::fs::remove_dir(dir).unwrap();
            return;
        }
    }
    panic!("no fresh directory proof");
}
