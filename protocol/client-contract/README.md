# StarDive Client Contract Fixtures

This directory holds machine-readable cross-platform test fixtures and the bidirectional parity ledger enforcing the [StarDive Brain↔Client Contract Specification](../../docs/design/client-contract.md) across:

- **Shared Python Brain**: `src/freefall/` → verified by [`tests/test_client_contract.py`](../../tests/test_client_contract.py)
- **macOS Swift Client**: `app/Sources/FreefallCore/` + `FreefallClient/` → verified by [`app/Tests/FreefallCoreTests/ClientContractTests.swift`](../../app/Tests/FreefallCoreTests/ClientContractTests.swift) and [`app/Tests/FreefallClientTests/ClientContractClientTests.swift`](../../app/Tests/FreefallClientTests/ClientContractClientTests.swift)
- **Windows / Linux Rust Client**: `clients/core/` + `clients/windows/` → verified by [`clients/core/tests/client_contract.rs`](../../clients/core/tests/client_contract.rs)

Run the three contract test suites directly from the repo root:

- Python: `.venv/bin/python -m pytest tests/test_client_contract.py`
- macOS Swift: `app/scripts/test.sh --filter ClientContract`
- Rust (Windows / Linux): `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-client-core --test client_contract`

## Files

| File | Purpose | Runners |
| --- | --- | --- |
| `parity_matrix.json` | **Bidirectional macOS ↔ Windows capability & security ledger (Scheme A)** — prevents either platform from silently drifting away from the other | Python (live), Swift (schema), Rust (schema) |
| `realtime_connection_cases.json` | Local connection timing records and rejected fields (`CAP-DIAG-02` / `R-TIME-13`) | Python and Windows bridge, Swift diagnostics, Rust wire exclusion |
| `budget_params.json` | Canonical per-task token budget defaults, presets (`0 / 1M / 2M / 5M`), soft-checkpoint defaults (`0`), and untrusted CWD keys | Python (live), Swift (schema), Rust (schema) |
| `platform_params.json` | Shared invariant constants & sanctioned OS adaptations — 100% live-asserted against production code | Python (live), Swift (live), Rust (live) |
| `error_codes.json` | Canonical wire error code catalog (aligned 1:1 with `seed_trace.ERRORS` and `protocol/freefall-protocol.v1.json`), `CommandResult` schema cases, `WireSink` zero-delivery cases, and end-to-end client receipt probes | Python, Swift (`FreefallClientTests`), Rust |
| `error_feedback_cases.json` | Structured `ErrorEvent` display-decision, settings-pane routing, and non-rewriting pass-through cases (`CAP-UX-02` / `A8`) | Python, Swift, Rust (`client_contract.rs` wire decode + `session_host.rs` routing) |
| `file_fallback_cases.json` | No-action file claim after the existing correction budget, standalone task error and non-final Live notice (`CAP-FILE-01`) | Python (`test_qwen_file_fallback.py`), Swift and Rust (wire decode), macOS and Windows (completion counters and next answer) |
| `gate1_cases.json` | Gate 1 temporal/epoch/takeover-cooldown & Gate 2–5 `FinalReviewGate` traces | Python (schema), Swift, Rust |
| `arbiter_cases.json` | Physical takeover `InputArbiter` & double-Esc `KillSwitch` traces | Python (schema), Swift, Rust |
| `takeover_resume_cases.json` | Initial and follow-up questions over text and Live, with no options or approval tokens | Python, Swift, Rust |
| `keys_cases.json` | Key alias normalization & combo parsing (`press`, `hold`, `release`) | Python (`darwin` + `win32`), Swift, Rust |
| `open_resolution.json` | Symmetric `CAP-OPEN-01` open target resolution fixtures (URL scheme/format validation, well-known & plain folder resolution, multi-ID app matching with `Identity` > `Localized` and fail-closed ties) | Python, Swift (`FreefallClientTests`), Rust (`freefall-windows` + `client_contract.rs`) |
| `self_quit_cases.json` | Symmetric `CAP-QUIT-01` / `R-QUIT-01` self-quit wire validation, `app.quit` capability opt-in gating, and fail-closed client execution gate matrix | Python, Swift (`FreefallClientTests`), Rust (`client_contract.rs`) |
| `plan_cases.json` | Cross-runner `EventPlan` fixtures (click, double, adaptive & polyline drag, scroll rounding, press modifier ordering, idempotent hold/release, UTF-16/CRLF chunking) | Python, Swift, Rust |
| `ax_guard_cases.json` | Cross-runner Gate 4 semantic safety fixtures (keywords, safe compounds, `help`/`identifier`, destructive chords, `R-G4-07` Backspace, fail-closed AX timeout) | Python (schema), Swift (`FreefallClientTests`), Rust |
| `client_state_cases.json` | Real wire-shape `client.state` fixtures serialized from macOS & Windows validated against `protocol/freefall-protocol.v1.json` and Python `WireGate` / `is_terminal_context` | Python, Swift (decode), Rust (decode/shape) |
| `memory_lifecycle_cases.json` | Memory pause, resume, explicit and legacy erasure, retained notes across matter renames, and separate terminal errors for incomplete erasure, failed resume and turn storage (`CAP-UX-05`) | Python (session and disk state), Swift and Rust (wire shapes and private export details excluded from errors) |
| `platform_forks_allowlist.json` | Baseline ceiling on `resolve_platform` / `sys.platform` / `.platform` sites in `src/freefall/{server,live,safety,brain}/` and known pre-Phase-2 unregistered client error tokens | Python |
| `pending_{python,swift,rust}.json` | Strict bidirectional divergence trackers: unlisted divergences fail immediately, and listed cases MUST fail until fixed so stale entries are deleted promptly | Python, Swift, Rust |

## Rules for Contributors & AI Agents

1. **Bidirectional Parity (Scheme A)**: Neither macOS nor Windows may add or alter a user-facing product capability, safety gate, or security hardening unilaterally. Implement both sides together, or explicitly register the other platform as `"status": "pending"` with `"reason"` and `"tracking"` in `parity_matrix.json`.
2. **Fixture Is the Source of Truth**: Encode target contract behavior in the JSON fixtures, never bug-compatibility workarounds. Track temporary known bugs in `pending_*.json` and delete them as soon as the fix lands.
3. **No Secret / Local Path Contamination**: Keep all fixture paths repo-relative and all tokens strictly synthetic.
