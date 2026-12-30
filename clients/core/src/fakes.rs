//! Fake OS backends: a fixture frame, a scripted accessibility tree, an input
//! recorder. They run on any OS and never touch the real screen, pointer or
//! keyboard, so the whole client is testable on a Mac.

use std::cell::RefCell;
use std::collections::HashMap;
use std::rc::Rc;
use std::time::Instant;

use crate::ax_guard::AxReadOutcome;
use crate::backend::{
    Accessibility, AxAction, Backends, Capture, Frame, Input, VisibleControlOutcome, VisibleControlsTable,
};
use crate::plan::{Held, PlannedEvent};
use crate::privacy::{AxNode, CapturePlan, ProcessProbe, TargetBinding};
use crate::protocol::{AxElement, DisplayInfo, Mode, Point};

/// 1280x800 JPEG: white, a blue button-sized block in the middle.
pub const FIXTURE_JPEG: &[u8] = include_bytes!("../fixtures/frame.jpg");
pub const FIXTURE_SIZE: [u32; 2] = [1280, 800];

pub struct FakeCapture {
    pub display: DisplayInfo,
    pub grabs: Rc<RefCell<u32>>,
    pub pending: Rc<RefCell<bool>>,
    pub stops: Rc<RefCell<u32>>,
    pub roi_mutated: Rc<RefCell<bool>>,
}

impl FakeCapture {
    pub fn new() -> Self {
        FakeCapture {
            display: DisplayInfo {
                id: 1,
                width_pt: 1280.0,
                height_pt: 800.0,
                scale: 1.0,
                origin: [0.0, 0.0],
            },
            grabs: Rc::new(RefCell::new(0)),
            pending: Rc::new(RefCell::new(false)),
            stops: Rc::new(RefCell::new(0)),
            roi_mutated: Rc::new(RefCell::new(false)),
        }
    }
}

impl Default for FakeCapture {
    fn default() -> Self {
        Self::new()
    }
}

impl Capture for FakeCapture {
    fn displays(&self) -> Vec<DisplayInfo> {
        vec![self.display.clone()]
    }
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        (display == self.display.id).then_some([
            self.display.origin[0],
            self.display.origin[1],
            self.display.width_pt,
            self.display.height_pt,
        ])
    }
    fn grab(&mut self, _display: u32, _plan: &CapturePlan) -> Result<Frame, String> {
        *self.grabs.borrow_mut() += 1;
        *self.pending.borrow_mut() = false;
        Ok(Frame {
            jpeg: FIXTURE_JPEG.to_vec(),
            width: FIXTURE_SIZE[0],
            height: FIXTURE_SIZE[1],
        })
    }
    fn has_pending_frame(&mut self) -> bool {
        *self.pending.borrow()
    }
    fn stop_capture(&mut self) {
        *self.stops.borrow_mut() += 1;
        *self.pending.borrow_mut() = false;
    }
    fn check_roi_mutated(&mut self, _source_seq: u32, _x: i32, _y: i32, _radius: u32) -> bool {
        *self.roi_mutated.borrow()
    }
}

pub type ScriptedPointPress = Option<Result<Option<&'static str>, String>>;
pub type ScriptedFocusedInsert = Option<Result<Option<&'static str>, String>>;
pub type VisibleActRecord = (String, u32, AxAction, bool);

#[derive(Default)]
pub struct FakeAccessibility {
    pub tree: Rc<RefCell<Vec<AxNode>>>,
    pub acted: Rc<RefCell<Vec<(String, AxAction)>>>,
    pub reads: Rc<RefCell<Vec<TargetBinding>>>,
    pub point_press: Rc<RefCell<ScriptedPointPress>>,
    pub point_press_calls: Rc<RefCell<Vec<(i32, i32, Mode)>>>,
    pub focused_insert: Rc<RefCell<ScriptedFocusedInsert>>,
    pub focused_inserts: Rc<RefCell<Vec<(String, Mode)>>>,
    pub visible_table: Rc<RefCell<Option<VisibleControlsTable>>>,
    pub visible_acted: Rc<RefCell<Vec<VisibleActRecord>>>,
    pub visible_fallback: Rc<RefCell<bool>>,
    pub review_outcome: Rc<RefCell<Option<AxReadOutcome>>>,
    posted_at: Option<Instant>,
}

impl Accessibility for FakeAccessibility {
    fn tree(&mut self, target: TargetBinding, _region: [f64; 4], _frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        self.reads.borrow_mut().push(target);
        Ok(self.tree.borrow().clone())
    }
    fn act(&mut self, _target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        let name = element.title.clone().or(element.label.clone()).unwrap_or_default();
        self.acted.borrow_mut().push((name, action.clone()));
        self.posted_at = Some(Instant::now());
        Ok(match action {
            AxAction::Press => "ax-press",
            AxAction::Focus => "ax-focus",
            AxAction::Insert(_) => "ax-insert",
        })
    }
    fn open_folder(&mut self, target: TargetBinding, element: &AxElement) -> Result<&'static str, String> {
        self.act(target, element, &AxAction::Press)
    }
    fn supports_visible_controls(&self) -> bool {
        self.visible_table.borrow().is_some()
    }
    fn visible_controls(
        &mut self,
        _region: [f64; 4],
        _frame: [u32; 2],
    ) -> Result<Option<VisibleControlsTable>, String> {
        Ok(self.visible_table.borrow().clone())
    }
    fn visible_control_center(&self, table: &str, n: u32) -> Option<(i64, i64)> {
        let snap = self.visible_table.borrow();
        let snap = snap.as_ref().filter(|t| t.token == table)?;
        let el = snap.elements.iter().find(|e| e.n == Some(n))?;
        Some((el.x + el.w / 2, el.y + el.h / 2))
    }
    fn visible_control_row(&self, table: &str, n: u32) -> Option<AxElement> {
        let snap = self.visible_table.borrow();
        let snap = snap.as_ref().filter(|t| t.token == table)?;
        snap.elements.iter().find(|e| e.n == Some(n)).cloned()
    }
    fn act_visible_control(
        &mut self,
        table: &str,
        n: u32,
        action: &AxAction,
        ax_only: bool,
    ) -> Result<VisibleControlOutcome, String> {
        self.posted_at = None;
        let center = {
            let snap = self.visible_table.borrow();
            let snap = snap.as_ref().filter(|t| t.token == table).ok_or("stale_target")?;
            let el = snap.elements.iter().find(|e| e.n == Some(n)).ok_or("stale_target")?;
            if el.enabled == Some(false) && !matches!(action, AxAction::Focus) {
                return Err("element_disabled".into());
            }
            (el.x + el.w / 2, el.y + el.h / 2)
        };
        self.visible_acted
            .borrow_mut()
            .push((table.to_string(), n, action.clone(), ax_only));
        if *self.visible_fallback.borrow() {
            if ax_only {
                return Err("ax_focus_failed".into());
            }
            return Ok(VisibleControlOutcome::FallbackCenter {
                frame_x: center.0,
                frame_y: center.1,
            });
        }
        self.posted_at = Some(Instant::now());
        Ok(VisibleControlOutcome::Dispatched(match action {
            AxAction::Press => "ax-press",
            AxAction::Focus => "ax-focus",
            AxAction::Insert(_) => "ax-value",
        }))
    }
    fn try_point_press(
        &mut self,
        x: f64,
        y: f64,
        mode: Mode,
        _target: Option<TargetBinding>,
    ) -> Result<Option<&'static str>, String> {
        self.posted_at = None;
        self.point_press_calls
            .borrow_mut()
            .push((x.round() as i32, y.round() as i32, mode));
        match self.point_press.borrow().clone() {
            Some(Ok(Some(via))) => {
                self.posted_at = Some(Instant::now());
                Ok(Some(via))
            }
            Some(Ok(None)) | None => Ok(None),
            Some(Err(err)) => {
                if err == "press_unverified" {
                    self.posted_at = Some(Instant::now());
                }
                Err(err)
            }
        }
    }
    fn try_focused_insert(
        &mut self,
        text: &str,
        mode: Mode,
        _target: Option<TargetBinding>,
    ) -> Result<Option<&'static str>, String> {
        self.posted_at = None;
        self.focused_inserts.borrow_mut().push((text.to_string(), mode));
        match self.focused_insert.borrow().clone() {
            Some(Ok(Some(via))) => {
                self.posted_at = Some(Instant::now());
                Ok(Some(via))
            }
            Some(Ok(None)) | None => Ok(None),
            Some(Err(err)) => {
                if err == "insertion_unverified" {
                    self.posted_at = Some(Instant::now());
                }
                Err(err)
            }
        }
    }
    fn take_posted_at(&mut self) -> Option<Instant> {
        self.posted_at.take()
    }
    fn review_point(&mut self, _x: f64, _y: f64, _target: Option<TargetBinding>) -> AxReadOutcome {
        self.review_outcome.borrow().clone().unwrap_or(AxReadOutcome::Empty)
    }
    fn review_focused(&mut self, _target: Option<TargetBinding>) -> AxReadOutcome {
        self.review_outcome.borrow().clone().unwrap_or(AxReadOutcome::Empty)
    }
}

/// Records what would be posted and what the agent would hold. `fail_after`
/// makes the next post stop after that many events, like a SendInput call
/// that Windows cuts short; the fake then releases, as a real backend must.
#[derive(Default)]
pub struct FakeInput {
    pub posted: Rc<RefCell<Vec<(Mode, PlannedEvent)>>>,
    pub held: Rc<RefCell<Held>>,
    /// Every release, with what it let go of.
    pub released: Rc<RefCell<Vec<Vec<String>>>>,
    pub fail_after: Rc<RefCell<Option<usize>>>,
}

impl Input for FakeInput {
    fn name(&self) -> &'static str {
        "fake"
    }
    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        let cut = self.fail_after.borrow_mut().take();
        for e in events.iter().take(cut.unwrap_or(usize::MAX)) {
            self.posted.borrow_mut().push((mode, e.clone()));
            self.held.borrow_mut().apply(e);
        }
        if cut.is_some_and(|n| n < events.len()) {
            self.release_all()?;
            return Err("post_permission_denied: blocked part way (fake)".into());
        }
        Ok(if mode == Mode::Background && target.is_some() {
            "pid-events"
        } else {
            "hid-events"
        })
    }
    fn held(&self) -> Vec<String> {
        self.held.borrow().names()
    }
    fn release_all(&mut self) -> Result<Vec<String>, String> {
        let ups = self.held.borrow().release_events();
        self.release_with(ups)
    }
    fn let_go(&mut self) -> Result<Vec<String>, String> {
        let ups = self.held.borrow().let_go_events();
        self.release_with(ups)
    }
}

impl FakeInput {
    fn release_with(&mut self, ups: Vec<PlannedEvent>) -> Result<Vec<String>, String> {
        let names = self.held.borrow().names();
        let mode = self.posted.borrow().last().map(|(m, _)| *m).unwrap_or(Mode::Drive);
        self.posted.borrow_mut().extend(ups.into_iter().map(|e| (mode, e)));
        self.held.borrow_mut().clear();
        self.released.borrow_mut().push(names.clone());
        Ok(names)
    }
}

#[derive(Default, Clone)]
pub struct FakeProbe {
    pub alive: Rc<RefCell<HashMap<u32, u64>>>,
    pub frontmost: Rc<RefCell<Option<Option<TargetBinding>>>>,
    pub pointer: Rc<RefCell<Option<Point>>>,
}

impl ProcessProbe for FakeProbe {
    fn start_time(&self, pid: u32) -> Option<u64> {
        self.alive.borrow().get(&pid).copied()
    }
    fn frontmost(&self) -> Option<Option<TargetBinding>> {
        *self.frontmost.borrow()
    }
    fn pointer(&self) -> Option<Point> {
        *self.pointer.borrow()
    }
}

/// Handles to inspect the fakes after they are boxed into `Backends`.
pub struct FakeHandles {
    pub grabs: Rc<RefCell<u32>>,
    pub pending: Rc<RefCell<bool>>,
    pub stops: Rc<RefCell<u32>>,
    pub roi_mutated: Rc<RefCell<bool>>,
    pub tree: Rc<RefCell<Vec<AxNode>>>,
    pub acted: Rc<RefCell<Vec<(String, AxAction)>>>,
    pub ax_reads: Rc<RefCell<Vec<TargetBinding>>>,
    pub point_press: Rc<RefCell<ScriptedPointPress>>,
    pub point_press_calls: Rc<RefCell<Vec<(i32, i32, Mode)>>>,
    pub focused_insert: Rc<RefCell<ScriptedFocusedInsert>>,
    pub focused_inserts: Rc<RefCell<Vec<(String, Mode)>>>,
    pub visible_table: Rc<RefCell<Option<VisibleControlsTable>>>,
    pub visible_acted: Rc<RefCell<Vec<VisibleActRecord>>>,
    pub visible_fallback: Rc<RefCell<bool>>,
    pub review_outcome: Rc<RefCell<Option<AxReadOutcome>>>,
    pub posted: Rc<RefCell<Vec<(Mode, PlannedEvent)>>>,
    pub held: Rc<RefCell<Held>>,
    pub released: Rc<RefCell<Vec<Vec<String>>>>,
    pub fail_after: Rc<RefCell<Option<usize>>>,
    pub alive: Rc<RefCell<HashMap<u32, u64>>>,
    pub frontmost: Rc<RefCell<Option<Option<TargetBinding>>>>,
    pub pointer: Rc<RefCell<Option<Point>>>,
}

/// Fake backends for single-screen offline tests.
pub fn backends() -> (Backends, FakeHandles) {
    let capture = FakeCapture::new();
    let probe = FakeProbe::default();
    let ax = FakeAccessibility::default();
    let input = FakeInput::default();
    let handles = FakeHandles {
        grabs: capture.grabs.clone(),
        pending: capture.pending.clone(),
        stops: capture.stops.clone(),
        roi_mutated: capture.roi_mutated.clone(),
        tree: ax.tree.clone(),
        acted: ax.acted.clone(),
        ax_reads: ax.reads.clone(),
        point_press: ax.point_press.clone(),
        point_press_calls: ax.point_press_calls.clone(),
        focused_insert: ax.focused_insert.clone(),
        focused_inserts: ax.focused_inserts.clone(),
        visible_table: ax.visible_table.clone(),
        visible_acted: ax.visible_acted.clone(),
        visible_fallback: ax.visible_fallback.clone(),
        review_outcome: ax.review_outcome.clone(),
        posted: input.posted.clone(),
        held: input.held.clone(),
        released: input.released.clone(),
        fail_after: input.fail_after.clone(),
        alive: probe.alive.clone(),
        frontmost: probe.frontmost.clone(),
        pointer: probe.pointer.clone(),
    };
    (
        Backends {
            capture: Box::new(capture),
            ax: Box::new(ax),
            input: Box::new(input),
            probe: Box::new(probe),
            overlay: None,
        },
        handles,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fake_accessibility_supports_ax_first_point_press_focused_insert_and_visible_controls() {
        let (mut b, h) = backends();
        assert!(!b.ax.supports_visible_controls());
        assert_eq!(b.ax.try_point_press(120.0, 240.0, Mode::Drive, None), Ok(None));
        assert!(b.ax.take_posted_at().is_none());

        *h.point_press.borrow_mut() = Some(Ok(Some("ax-press")));
        assert_eq!(
            b.ax.try_point_press(120.0, 240.0, Mode::Drive, None),
            Ok(Some("ax-press"))
        );
        assert!(b.ax.take_posted_at().is_some());

        *h.focused_insert.borrow_mut() = Some(Ok(Some("ax-value")));
        assert_eq!(
            b.ax.try_focused_insert("StarDive", Mode::Drive, None),
            Ok(Some("ax-value"))
        );
        assert!(b.ax.take_posted_at().is_some());

        let row = AxElement {
            local_row: None,
            n: Some(1),
            role: "button".into(),
            title: Some("设置".into()),
            label: None,
            placeholder: None,
            id: Some("u1|btn_settings".into()),
            value: None,
            help: None,
            ancestor: None,
            dialog: None,
            layer: None,
            enabled: None,
            can_type: None,
            window: Some(1),
            x: 100,
            y: 200,
            w: 80,
            h: 30,
        };
        *h.visible_table.borrow_mut() = Some(VisibleControlsTable {
            token: "ui_fake_1".into(),
            elements: vec![row],
        });
        assert!(b.ax.supports_visible_controls());
        assert_eq!(b.ax.visible_control_center("ui_fake_1", 1), Some((140, 215)));
        assert_eq!(
            b.ax.act_visible_control("ui_fake_1", 1, &AxAction::Press, false),
            Ok(VisibleControlOutcome::Dispatched("ax-press"))
        );

        *h.visible_fallback.borrow_mut() = true;
        assert_eq!(
            b.ax.act_visible_control("ui_fake_1", 1, &AxAction::Press, true),
            Err("ax_focus_failed".into())
        );
        assert_eq!(
            b.ax.act_visible_control("ui_fake_1", 1, &AxAction::Press, false),
            Ok(VisibleControlOutcome::FallbackCenter {
                frame_x: 140,
                frame_y: 215
            })
        );
    }
}
