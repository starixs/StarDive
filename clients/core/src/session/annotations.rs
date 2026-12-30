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

    pub(super) fn annotation(
        &mut self,
        c: &WireCommand,
        original: String,
        parsed_point: bool,
    ) -> Result<Value, String> {
        if c.confirm_token.is_some() || c.open_folder.is_some() || c.line.len() > lines::MAX_ANNOTATION_BYTES {
            return Err(original);
        }
        let has_draw_overlay = self.b.overlay.as_ref().is_some_and(|o| o.supports_draw());
        let trimmed = c.line.trim();
        let verb = trimmed
            .split(|ch: char| !(ch.is_ascii_alphabetic() || ch == '_'))
            .next()
            .unwrap_or("")
            .to_ascii_lowercase();
        if verb != "copy" && !has_draw_overlay {
            return Err(original);
        }
        let can_bind = self.cfg.owner_token.is_some() && self.b.input.screen_background();
        safety::check_mode(self.cfg.mode, c.mode, can_bind)?;
        if trimmed == "clear" && c.element.is_none() {
            self.b.overlay.as_mut().unwrap().clear();
            return Ok(json!({"via":"overlay"}));
        }
        if c.element.is_some() {
            return Err("no_target_app".into());
        }
        // Only the Windows coordinate path can ask the shared parser for a point.
        let coordinate_point = parsed_point && verb == "point";
        if !coordinate_point && verb != "copy" && !draw::is_draw_verb(&draw::alias(&verb)) {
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
        if c.seq.is_some() && c.frame_seq.is_some() && c.seq != c.frame_seq {
            return Err("stale_target".into());
        }
        self.b.capture.verify_display()?;
        let current_bounds = self.b.capture.display_bounds(self.cfg.scope.display());

        if verb == "copy"
            && let Some(img) = &c.image
        {
            let Some(bounds) = current_bounds else {
                return Err("stale_target".into());
            };
            let mapping_opt = self
                .frames
                .iter()
                .find(|(s, _)| *s == seq)
                .map(|(_, m)| *m)
                .filter(|m| self.frames.back().is_some_and(|(_, back)| back.region == m.region) && m.region == bounds);
            let (fw, fh) = match mapping_opt {
                Some(m) => (Some(i64::from(m.frame[0])), Some(i64::from(m.frame[1]))),
                None => (None, None),
            };
            let Some(Parsed::Command(cmd)) = parse_line(&c.line, fw, fh, 0, None, true) else {
                return Err(original);
            };
            if cmd.verb != "copy" {
                return Err(original);
            }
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
            if let Some(mapping) = mapping_opt {
                if x >= mapping.frame[0] || y >= mapping.frame[1] {
                    return Err("bad_command: crop outside shared frame".into());
                }
                let clipped_w = width.min(mapping.frame[0] - x);
                let clipped_h = height.min(mapping.frame[1] - y);
                if clipped_w < 2 || clipped_h < 2 {
                    return Err("bad_command: crop outside shared frame".into());
                }
                let mut args = Value::Object(cmd.args);
                args["w"] = json!(clipped_w);
                args["h"] = json!(clipped_h);
                if let Some(overlay) = self.b.overlay.as_mut().filter(|o| o.supports_draw()) {
                    overlay.check_area("box", &args, mapping)?;
                }
                self.b.capture.copy_image(&img.png)?;
                args["color"] = json!("green");
                let highlighted = self
                    .b
                    .overlay
                    .as_mut()
                    .filter(|o| o.supports_draw())
                    .is_some_and(|overlay| overlay.annotate("box", args, mapping).is_ok());
                return Ok(json!({"via":"clipboard","copied":"picture","highlighted":highlighted}));
            }
            if width < 2 || height < 2 {
                return Err("bad_command: invalid crop".into());
            }
            if let Some(overlay) = self.b.overlay.as_mut().filter(|o| o.supports_draw()) {
                let dw = (bounds[2].round().max(1.0) as u32).max(8);
                let dh = (bounds[3].round().max(1.0) as u32).max(8);
                let full_mapping = Mapping {
                    frame: [dw, dh],
                    region: bounds,
                };
                let full_box = json!({"x": 0, "y": 0, "w": dw, "h": dh});
                overlay.check_area("box", &full_box, full_mapping)?;
            }
            self.b.capture.copy_image(&img.png)?;
            return Ok(json!({"via":"clipboard","copied":"picture","highlighted":false}));
        }

        let Some((_, mapping)) = self.frames.iter().find(|(s, _)| *s == seq) else {
            return Err(if self.frames.is_empty() {
                "no_frame_mapping".into()
            } else {
                "stale_target".into()
            });
        };
        let mapping = *mapping;
        if self.frames.back().is_none_or(|(_, m)| m.region != mapping.region) || current_bounds != Some(mapping.region)
        {
            return Err("stale_target".into());
        }
        let [w, h] = mapping.frame.map(i64::from);
        let Some(Parsed::Command(cmd)) = parse_line(&c.line, Some(w), Some(h), 0, None, true) else {
            return Err(original);
        };
        if cmd.verb.starts_with("el_") {
            return Err(original);
        }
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
            if let Some(overlay) = self.b.overlay.as_mut().filter(|o| o.supports_draw()) {
                overlay.check_area("box", &args, mapping)?;
            }
            self.b.capture.copy_region(seq, rect)?;
            args["color"] = json!("green");
            let highlighted = self
                .b
                .overlay
                .as_mut()
                .filter(|o| o.supports_draw())
                .is_some_and(|overlay| overlay.annotate("box", args, mapping).is_ok());
            return Ok(json!({"via":"clipboard","copied":"picture","highlighted":highlighted}));
        }
        let shape = match cmd.verb.as_str() {
            "point_at" if coordinate_point => "point",
            verb if draw::is_any_draw_verb(verb) => draw::base_verb(verb),
            _ => return Err(original),
        };
        let overlay = self.b.overlay.as_mut().ok_or(original)?;
        overlay.annotate(shape, Value::Object(cmd.args), mapping)?;
        Ok(json!({"via":"overlay"}))
    }
}
