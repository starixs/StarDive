//! Command-stream annotations use the same grammar and frame bounds as the brain.
use super::*;
use freefall_lines::{Parsed, draw, parse_line};

impl<T: Transport> Client<T> {
    pub fn dismiss_latest(&mut self) -> Result<(), String> {
        if let Some(ids) = self.b.overlay.as_mut().and_then(|o| o.dismiss_latest()) {
            self.send(ev::DRAW_EVENT, &json!({"kind":"dismissed","by":"user","ids":ids}))?;
        }
        Ok(())
    }

    pub fn dismiss_ink(&mut self) -> Result<(), String> {
        if let Some(overlay) = self.b.overlay.as_mut().filter(|o| o.supports_draw()) {
            overlay.clear();
            self.send(ev::DRAW_EVENT, &json!({"kind":"cleared","by":"user","ids":[]}))?;
        }
        Ok(())
    }

    pub(super) fn annotation(&mut self, c: &WireCommand, original: String) -> Result<Value, String> {
        if !self.b.overlay.as_ref().is_some_and(|o| o.supports_draw())
            || c.confirm_token.is_some()
            || c.open_folder.is_some()
            || c.line.len() > 32768
        {
            return Err(original);
        }
        let can_bind = self.cfg.owner_token.is_some() && self.b.input.screen_background();
        safety::check_mode(self.cfg.mode, c.mode, can_bind)?;
        if c.line.trim() == "clear" && c.element.is_none() {
            self.b.overlay.as_mut().unwrap().clear();
            return Ok(json!({"via":"overlay"}));
        }
        if c.element.is_some() {
            return Err("no_target_app".into());
        }
        let verb = c
            .line
            .trim()
            .split(|ch: char| !(ch.is_ascii_alphabetic() || ch == '_'))
            .next()
            .unwrap_or("")
            .to_ascii_lowercase();
        if verb != "copy" && !draw::is_draw_verb(&draw::alias(&verb)) {
            return Err(original);
        }
        if c.target
            .as_ref()
            .and_then(|t| t.display)
            .is_some_and(|d| d != self.cfg.scope.display())
        {
            return Err("stale_target".into());
        }
        let seq = c.frame_seq.or(c.seq).ok_or_else(|| original.clone())?;
        if self.frames_held.is_some() {
            return Err("stale_target".into());
        }
        let Some((_, mapping)) = self.frames.iter().find(|(s, _)| *s == seq) else {
            return Err("no_frame_mapping".into());
        };
        let mapping = *mapping;
        if c.seq.is_some_and(|s| s != seq) || self.frames.back().is_none_or(|(_, m)| m.region != mapping.region) {
            return Err("stale_target".into());
        }
        self.b.capture.verify_display()?;
        if self.b.capture.display_bounds(self.cfg.scope.display()) != Some(mapping.region) {
            return Err("stale_target".into());
        }
        let [w, h] = mapping.frame.map(i64::from);
        let Some(Parsed::Command(cmd)) = parse_line(&c.line, Some(w), Some(h), 0, None, true) else {
            return Err(original);
        };
        if cmd.verb.starts_with("el_") {
            return Err(original);
        }
        let overlay = self.b.overlay.as_mut().unwrap();
        if cmd.verb == "copy" {
            if c.readonly_mode == Some(true) {
                self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
                return Err("readonly_mode".into());
            }
            let mut rect = [0u32; 4];
            for (slot, k) in rect.iter_mut().zip(["x", "y", "w", "h"]) {
                *slot = cmd.args[k]
                    .as_u64()
                    .and_then(|v| v.try_into().ok())
                    .ok_or("bad_command: invalid crop")?;
            }
            let [x, y, width, height] = rect;
            if x.checked_add(width).is_none_or(|n| n > mapping.frame[0])
                || y.checked_add(height).is_none_or(|n| n > mapping.frame[1])
            {
                return Err("bad_command: crop outside shared frame".into());
            }
            let mut args = Value::Object(cmd.args);
            overlay.check_area("box", &args, mapping)?;
            self.b.capture.copy_region(seq, rect)?;
            args["color"] = json!("green");
            let highlighted = overlay.annotate("box", args, mapping).is_ok();
            return Ok(json!({"via":"clipboard","copied":"picture","highlighted":highlighted}));
        }
        if !draw::is_any_draw_verb(&cmd.verb) {
            return Err(original);
        }
        overlay.annotate(draw::base_verb(&cmd.verb), Value::Object(cmd.args), mapping)?;
        Ok(json!({"via":"overlay"}))
    }
}
