//! R-G4-11: keep a live, named focus while a choice is displayed. No OS identity leaves the client.
use super::*;

pub(super) const FOCUS_TTL: Duration = Duration::from_secs(5);
const REFRESH_AFTER: Duration = Duration::from_secs(4);
const QUESTION_TTL: Duration = Duration::from_secs(120);

pub(super) struct QuestionFocus {
    display: u32,
    region: [f64; 4],
    editing: bool,
    stamp: Vec<u8>,
    pub(super) deadline: Instant,
}

pub(super) fn wire_focus(snap: &ax_guard::AxTargetSnapshot, after_cmd: Option<String>) -> Option<AxFocus> {
    let title = [&snap.title, &snap.label, &snap.help]
        .into_iter()
        .find(|s| !s.is_empty())
        .cloned()
        .unwrap_or_default();
    let role = normalize_focus_role(&snap.role);
    if role.is_empty() || (title.is_empty() && snap.dialog.is_empty() && role == "control") {
        return None;
    }
    Some(AxFocus {
        role,
        title,
        context: (!snap.dialog.is_empty()).then(|| snap.dialog.clone()),
        after_cmd,
    })
}

impl<T: Transport> Client<T> {
    pub(super) fn observe_question(&mut self, kind: Option<&str>, options: Option<&[String]>) {
        let prior = self.question_focus.take();
        let choices = options.is_some_and(|list| list.len() >= 2 && list.iter().all(|s| !s.trim().is_empty()));
        let followup = options.is_none() && prior.is_some();
        if kind != Some("question") || !(choices || followup) {
            return;
        }
        // Only a current, already published command focus can start a binding.
        // A free-form follow-up may inherit that proof, never start one.
        let Some((_, Some(bundle), _, None, Some(sent), _)) = &self.last_state_wire else {
            return;
        };
        let front = self.b.probe.frontmost();
        let Some(focus) = self.active_ax_focus(front) else {
            return;
        };
        if self.resolve_frontmost_bundle(front.flatten()).as_ref() != Some(bundle)
            || *sent != (focus.role, focus.title, focus.context, focus.after_cmd)
        {
            return;
        }
        self.question_focus = self.read_question_focus(front, prior.as_ref(), Instant::now() + QUESTION_TTL);
        if self.question_focus.is_none() {
            self.last_ax_focus = None;
        }
    }

    pub(super) fn refresh_question_focus(
        &mut self,
        front: Option<Option<TargetBinding>>,
        submitting: bool,
    ) -> Option<bool> {
        let mut previous = self.question_focus.take()?;
        let (_, owner, at) = self.last_ax_focus.as_ref()?;
        if self.frames_held.is_some()
            || self.frames_held_pending_since.is_some()
            || self.takeover_pending
            || self.stopped()
            || self.screens_asleep()
            || self.cfg.mode != Mode::Drive
            || previous.display != self.cfg.scope.display()
            || self.b.capture.verify_display().is_err()
            || self.b.capture.display_bounds(previous.display) != Some(previous.region)
            || Instant::now() >= previous.deadline
            || self.dialogue_confirm.is_some()
            || self.app_quit_dispatched
            || (!previous.editing && at.elapsed() >= FOCUS_TTL)
        {
            self.last_ax_focus = None;
            return None;
        }
        if *owner != front {
            if !submitting && front.flatten().is_some() && self.b.probe.editing_reply(&previous.stamp) {
                previous.editing = true;
                self.question_focus = Some(previous);
                return Some(true);
            }
            self.last_ax_focus = None;
            return None;
        }
        if !submitting && !previous.editing && at.elapsed() < REFRESH_AFTER {
            self.question_focus = Some(previous);
            return None;
        }
        self.question_focus = self.read_question_focus(front, Some(&previous), previous.deadline);
        if self.question_focus.is_none() {
            // A failed probe is a gap. Never revive a cached field on return.
            self.last_ax_focus = None;
            return None;
        }
        previous.editing.then_some(false)
    }

    fn read_question_focus(
        &mut self,
        front: Option<Option<TargetBinding>>,
        previous: Option<&QuestionFocus>,
        deadline: Instant,
    ) -> Option<QuestionFocus> {
        let target = front??;
        // During editing the old observation is only a comparison value. Never
        // publish it as current. Handback needs a fresh, bracketed UIA read.
        let restoring = previous.is_some_and(|old| old.editing);
        let (current, owner, at) = self.last_ax_focus.as_ref()?;
        if front != *owner || (!restoring && at.elapsed() >= FOCUS_TTL) || self.frames_held.is_some() {
            return None;
        }
        if self.cfg.mode != Mode::Drive
            || self.frames_held_pending_since.is_some()
            || self.screens_asleep()
            || self.stopped()
            || self.takeover_pending
            || self.dialogue_confirm.is_some()
            || self.app_quit_dispatched
            || target.pid == 0
            || target.start_time == 0
            || self.b.probe.start_time(target.pid) != Some(target.start_time)
            || current.title.trim().is_empty()
            || current.role.trim().is_empty()
            || current.context.as_ref().is_some_and(|v| v.trim().is_empty())
            || current.after_cmd.as_ref().is_none_or(|id| id.trim().is_empty())
            || current.after_cmd != self.last_finished_cmd_id
        {
            return None;
        }
        let display = self.cfg.scope.display();
        self.b.capture.verify_display().ok()?;
        let region = self.b.capture.display_bounds(display)?;
        if !region.iter().all(|n| n.is_finite()) || region[2] <= 0.0 || region[3] <= 0.0 {
            return None;
        }
        let stamp = self.b.probe.question_focus_stamp(target)?;
        if stamp.is_empty()
            || previous.is_some_and(|old| {
                old.stamp != stamp || old.display != display || old.region != region || Instant::now() >= old.deadline
            })
        {
            return None;
        }
        let began = Instant::now();
        let observation = self.b.ax.review_focused(Some(target));
        let focus = wire_focus(observation.snapshot()?, current.after_cmd.clone())?;
        // Bracket the normal AX read with the same process/window/control witness.
        // Refuse even a successful late read if the original evidence has expired.
        if &focus != current
            || self.b.probe.question_focus_stamp(target)? != stamp
            || self.b.probe.frontmost() != front
            || self.b.probe.start_time(target.pid) != Some(target.start_time)
            || self.b.capture.verify_display().is_err()
            || self.b.capture.display_bounds(display) != Some(region)
            || self.screens_asleep()
            || self.stopped()
            || (!restoring && self.active_ax_focus(front).is_none())
            || Instant::now() >= deadline
        {
            return None;
        }
        self.last_ax_focus = Some((focus, front, began));
        Some(QuestionFocus {
            display,
            region,
            editing: false,
            stamp,
            deadline,
        })
    }
}
