//! Audio controls for a single live session. The capture gate stays closed until
//! the current server has accepted a resume on that same connection.
use std::time::{Duration, Instant};

use freefall_client_core::{Client, transport::Transport};

pub(crate) fn negotiate_playback(official: bool, supported: bool, read: Option<bool>) -> bool {
    supported && !official && read == Some(true)
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum MicUpdate {
    Ignored,
    Listening,
    Paused,
    Ended { muted: bool, resuming: bool },
}

/// Only a server acknowledgement can distinguish a paused task from an ended call.
/// Qwen can be executing well before the first task.updated event.
#[derive(Clone, Copy, Debug)]
pub(crate) enum LiveMic {
    Listening,
    Pausing(Instant),
    Paused,
    Resuming(Instant),
}

impl LiveMic {
    pub(crate) fn observe(&mut self, on: bool, task_active: Option<bool>) -> MicUpdate {
        if !on && task_active == Some(true) {
            *self = Self::Paused;
            MicUpdate::Paused
        } else if !on {
            MicUpdate::Ended {
                muted: matches!(self, Self::Paused | Self::Pausing(_)),
                resuming: matches!(self, Self::Resuming(_)),
            }
        } else if matches!(self, Self::Paused | Self::Pausing(_)) {
            // A delayed pre-pause state cannot authorize microphone access.
            MicUpdate::Ignored
        } else {
            *self = Self::Listening;
            MicUpdate::Listening
        }
    }

    pub(crate) fn timed_out(self, now: Instant, limit: Duration) -> bool {
        matches!(self, Self::Pausing(t) | Self::Resuming(t) if now.saturating_duration_since(t) >= limit)
    }

    pub(crate) fn request<T: Transport>(
        &mut self,
        client: &mut Client<T>,
        active: bool,
        idle: bool,
        provider: &str,
        speak: bool,
    ) -> Result<(), String> {
        match (*self, active) {
            (Self::Listening, false) => {
                // A silence timeout must not submit a half-heard utterance.
                if idle {
                    client.discard_live_audio()?;
                }
                client.stop_live(true)?;
                *self = Self::Pausing(Instant::now());
            }
            (Self::Paused, true) => {
                client.resume_live(Some(provider), speak)?;
                *self = Self::Resuming(Instant::now());
            }
            _ => {}
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::{
        ClientConfig, fakes,
        transport::{Incoming, MemTransport, mem_pair},
    };
    use serde_json::{Value, json};

    fn next(peer: &mut MemTransport, kind: &str) -> Value {
        let Some(Incoming::Text(text)) = peer.recv(Duration::ZERO).unwrap() else {
            panic!("expected {kind}")
        };
        let event: Value = serde_json::from_str(&text).unwrap();
        assert_eq!(event["type"], kind);
        event["data"].clone()
    }

    #[test]
    fn working_before_task_update_keeps_task_and_waits_for_ack_before_resume() {
        let (backends, _) = fakes::backends();
        let (end, mut peer) = mem_pair();
        let mut client = Client::new(ClientConfig::new("stardive-windows/0.1"), end, backends);
        let mut mic = LiveMic::Listening;
        let provider = "raixis-realtime:qwen3.8-omni-flash-realtime";
        peer.send_text(json!({"type":"computer.label.updated","data":{"label":"Working"}}).to_string())
            .unwrap();
        assert!(client.pump(Duration::ZERO).unwrap().is_some());
        mic.request(&mut client, false, false, provider, false).unwrap();
        assert_eq!(next(&mut peer, "live.stop"), json!({"keep_task":true}));
        assert_eq!(mic.observe(true, None), MicUpdate::Ignored);
        mic.request(&mut client, true, false, provider, false).unwrap();
        assert_eq!(peer.recv(Duration::ZERO).unwrap(), None);
        assert_eq!(mic.observe(false, Some(true)), MicUpdate::Paused);
        mic.request(&mut client, true, false, provider, false).unwrap();
        assert_eq!(
            next(&mut peer, "live.start"),
            json!({"provider":provider,"speak":false})
        );
        assert_eq!(mic.observe(true, Some(true)), MicUpdate::Listening);
        assert_eq!(peer.recv(Duration::ZERO).unwrap(), None);
    }

    #[test]
    fn idle_discards_unfinished_speech_and_a_hard_stop_keeps_nothing() {
        let (backends, _) = fakes::backends();
        let (end, mut peer) = mem_pair();
        let mut client = Client::new(ClientConfig::new("stardive-windows/0.1"), end, backends);
        peer.send_text(
            json!({"type":"session.created","data":{"session":"s1","brain":"test","discard_audio":true}}).to_string(),
        )
        .unwrap();
        assert!(client.pump(Duration::ZERO).unwrap().is_some());
        let mut mic = LiveMic::Listening;
        mic.request(&mut client, false, true, "test", false).unwrap();
        assert_eq!(next(&mut peer, "input.audio.end"), json!({"discard":true}));
        assert_eq!(next(&mut peer, "live.stop"), json!({"keep_task":true}));
        assert_eq!(
            mic.observe(false, None),
            MicUpdate::Ended {
                muted: true,
                resuming: false
            }
        );
        client.stop_live(false).unwrap();
        assert_ne!(next(&mut peer, "live.stop")["keep_task"], true);
    }

    #[test]
    fn idle_pauses_without_an_audio_end_when_discard_is_not_supported() {
        for data in [
            json!({"session":"s1","brain":"test"}),
            json!({"session":"s1","brain":"test","discard_audio":false}),
        ] {
            let (backends, _) = fakes::backends();
            let (end, mut peer) = mem_pair();
            let mut client = Client::new(ClientConfig::new("stardive-windows/0.1"), end, backends);
            peer.send_text(json!({"type":"session.created","data":data}).to_string())
                .unwrap();
            assert!(client.pump(Duration::ZERO).unwrap().is_some());
            let mut mic = LiveMic::Listening;
            mic.request(&mut client, false, true, "test", false).unwrap();
            assert_eq!(next(&mut peer, "live.stop"), json!({"keep_task":true}));
            assert_eq!(peer.recv(Duration::ZERO).unwrap(), None);
        }
    }

    #[test]
    fn missing_ack_is_bounded_and_late_retirement_cannot_resume_capture() {
        let now = Instant::now();
        let limit = Duration::from_secs(15);
        for mic in [LiveMic::Pausing(now), LiveMic::Resuming(now)] {
            assert!(!mic.timed_out(now, limit));
            assert!(mic.timed_out(now + limit, limit));
        }
        assert!(!LiveMic::Paused.timed_out(now + limit, limit));
        assert_eq!(
            LiveMic::Resuming(now).observe(false, Some(false)),
            MicUpdate::Ended {
                muted: false,
                resuming: true
            }
        );
    }

    #[test]
    fn native_playback_requires_an_explicit_preference_and_supported_edition_and_route() {
        assert!(!negotiate_playback(true, true, Some(true)));
        assert!(!negotiate_playback(false, true, None));
        assert!(!negotiate_playback(false, true, Some(false)));
        assert!(!negotiate_playback(false, false, Some(true)));
        assert!(negotiate_playback(false, true, Some(true)));
    }
}
