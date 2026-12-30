//! Explicit `seed.jev` opt-in & Windows Desktop default handshake verification (`CAP-PROTO-03`).

use std::time::Duration;

use freefall_client_core::fakes;
use freefall_client_core::owner;
use freefall_client_core::protocol::{Envelope, Mode, ev};
use freefall_client_core::session::{Client, ClientConfig};
use freefall_client_core::transport::{Incoming, MemTransport, Transport, mem_pair};
use serde_json::{Value, json};

fn recv_envelope(peer: &mut MemTransport) -> Envelope {
    match peer.recv(Duration::from_secs(1)).unwrap().unwrap() {
        Incoming::Text(text) => serde_json::from_str(&text).unwrap(),
        other => panic!("expected text envelope, got {other:?}"),
    }
}

fn handshake_capabilities(cfg: ClientConfig) -> Vec<String> {
    let (client_end, mut brain_end) = mem_pair();
    let (backends, _handles) = fakes::backends();
    let token = cfg.owner_token.clone();
    let mut client = Client::new(cfg, client_end, backends);

    let peer = std::thread::spawn(move || {
        let create = recv_envelope(&mut brain_end);
        assert_eq!(create.kind, ev::SESSION_CREATE);
        let mut created_data = json!({
            "session": "s_jev",
            "brain": "freefall/0.2",
            "provider": "local:fake",
        });
        if let (Some(tok), Some(nonce)) = (token.as_deref(), create.data["owner_nonce"].as_str()) {
            created_data["owner_proof"] = json!(owner::proof(tok, owner::Role::Brain, nonce));
        }
        let created = Envelope {
            kind: ev::SESSION_CREATED.into(),
            id: None,
            session: Some("s_jev".into()),
            ts: 0.0,
            data: created_data,
        };
        brain_end
            .send_text(serde_json::to_string(&created).unwrap())
            .unwrap();
        create.data
    });

    client.start(Duration::from_secs(1)).unwrap();
    let create_data: Value = peer.join().unwrap();
    create_data["capabilities"]
        .as_array()
        .expect("session.create must include capabilities array")
        .iter()
        .filter_map(|v| v.as_str().map(str::to_owned))
        .collect()
}

fn has_cap(caps: &[String], expected: &str) -> bool {
    caps.iter().any(|cap| cap == expected)
}

#[test]
fn default_client_config_and_windows_desktop_live_config_never_advertise_seed_jev() {
    // 1. Default ClientConfig keeps advertise_jev = false and never advertises seed.jev.
    let default_cfg = ClientConfig::new("stardive-windows/0.2");
    assert!(!default_cfg.advertise_jev);
    let default_caps = handshake_capabilities(default_cfg);
    assert!(
        !has_cap(&default_caps, "seed.jev"),
        "default ClientConfig must not advertise seed.jev: {default_caps:?}"
    );
    assert!(!has_cap(&default_caps, "seed.direct"));

    // 2. Windows Desktop session_host.rs live/direct Drive config (advertise_jev omitted)
    //    advertises live + seed.direct, but never seed.jev unsolicited.
    let mut win_desktop_cfg = ClientConfig::new("stardive-windows/0.2");
    win_desktop_cfg.mode = Mode::Drive;
    win_desktop_cfg.advertise_live = true;
    win_desktop_cfg.advertise_seed_direct = true;
    win_desktop_cfg.advertise_ui_surface = true;
    win_desktop_cfg.advertise_ui_pinned = true;
    win_desktop_cfg.owner_token = Some("owner-secret".into());
    assert!(!win_desktop_cfg.advertise_jev);

    let desktop_caps = handshake_capabilities(win_desktop_cfg);
    assert!(has_cap(&desktop_caps, "live"));
    assert!(has_cap(&desktop_caps, "voice.out"));
    assert!(has_cap(&desktop_caps, "seed.direct"));
    assert!(
        !has_cap(&desktop_caps, "seed.jev"),
        "Windows Desktop default config must never advertise seed.jev unsolicited: {desktop_caps:?}"
    );
}

#[test]
fn explicit_advertise_jev_opt_in_advertises_seed_jev_only_with_direct_owner_drive() {
    // 1. Explicit opt-in alongside live + seed.direct + owner_token + Drive emits seed.jev.
    let mut opt_in = ClientConfig::new("stardive-windows/0.2");
    opt_in.mode = Mode::Drive;
    opt_in.advertise_live = true;
    opt_in.advertise_seed_direct = true;
    opt_in.advertise_jev = true;
    opt_in.owner_token = Some("owner-secret".into());

    let opt_in_caps = handshake_capabilities(opt_in);
    assert!(has_cap(&opt_in_caps, "seed.direct"));
    assert!(
        has_cap(&opt_in_caps, "seed.jev"),
        "explicit advertise_jev=true must emit seed.jev in session.create: {opt_in_caps:?}"
    );

    // 2. Even with advertise_jev=true, missing any prerequisite must withhold seed.jev.
    for (mode, live, direct, token) in [
        (Mode::Drive, false, true, Some("owner-secret")),
        (Mode::Drive, true, false, Some("owner-secret")),
        (Mode::Drive, true, true, None),
        (Mode::Background, true, true, Some("owner-secret")),
    ] {
        let mut gated = ClientConfig::new("stardive-windows/0.2");
        gated.mode = mode;
        gated.advertise_live = live;
        gated.advertise_seed_direct = direct;
        gated.advertise_jev = true;
        gated.owner_token = token.map(str::to_owned);

        let caps = handshake_capabilities(gated);
        assert!(
            !has_cap(&caps, "seed.jev"),
            "seed.jev must stay gated when prerequisites are unmet ({mode:?}, live={live}, direct={direct}, token={}): {caps:?}",
            token.is_some()
        );
    }
}
