# Brain↔Client Shared Contract Fixtures

This directory holds machine-readable cross-platform test fixtures enforcing the [StarDive Brain↔Client Contract Specification](../../docs/design/client-contract.md) across the Python brain (`src/freefall/`), macOS Swift client (`app/Sources/FreefallCore/`), and Windows/Linux Rust client core (`clients/core/`).

> Integration order: `#843` (Rust core & Windows engine) → `#844` (Windows desktop shell) → `#842` (Python shared brain) → `#841` (this contract & fixture suite). `error_codes.json` and `pending_rust.json` reflect the integrated post-`#843`/`#844`/`#842` baseline.

## Fixture Catalog

| File | Scope & Case Count | Consumers |
|---|---|---|
| `error_codes.json` | `54` canonical wire/brain error codes (`48` in `seed_trace.ERRORS`, `16` in `freefall-protocol.v1.json` `x-client-errors`), `13` brain zero-delivery (`not_executed`) receipt cases, and `10` Rust `Client<MemTransport>` wire receipt probes (`WireCommand`-validated in Python & Swift). | Python, Swift, Rust |
| `gate1_cases.json` | `15` multi-step `FinalReviewGate` state-machine traces: monotonic epoch floor, `effective_ts = min(frame_ts, captured_ts)` vs `last_interrupt_ts`, `0.45 s` physical takeover cooldown & extension, `readonly_mode`, 5-gate short-circuit priority, `wait` `elapsed_credit_ms` deduction, annotation fencing, and `resetEpochForNewLiveRun()`. | Python (schema), Swift, Rust |
| `arbiter_cases.json` | `12` `InputArbiter` & `KillSwitch` traces: double-Esc `kill_all` within `1.0 s` (idle & busy), post-kill reset, single-Esc busy interrupt, agent-tagged self-event immunity (`0x05C7_D1FE`), and `PointerTolerance` (`sensitive`, `standard`, `assistive` `0.50 s` / `48 pt` travel). | Python (schema), Swift, Rust |
| `keys_cases.json` | `30` key alias normalization (`delete`/`backspace`/`bksp` → `"delete"`, `forwarddelete`/`del` → `"forwarddelete"`, modifier aliases across `press`/`hold`/`release`) and `press` combo parsing cases (`cmd++`, spacing, malformed `+` rejection, unknown key rejection). | Python (`act.keys` & `commands.parse_line`), Swift (`Keys` & `CommandParser`), Rust (`lines::parse`) |
| `platform_params.json` | Contract-sanctioned constants and OS-specific adaptation parameters (scroll `40 px/line`, drag `50 ms / 8 steps / 12 ms`, takeover cooldown `0.45 s`, secure-field hold report debounce `2.0 s`, per-OS typing chunking/pacing). | Python (schema), Swift, Rust |
| `pending_python.json` | `2` tracked `keys_cases_win32` entries where `src/freefall/act/keys.py` maps `"delete"` under `sys.platform == "win32"`. | Python |
| `pending_swift.json` | `0` tracked Swift `FreefallCore` divergences. | Python (integrity), Swift |
| `pending_rust.json` | `12` tracked `keys_cases` entries (`KEY-14..25`) where `clients/core/src/lines.rs` defers alias normalization and unknown-key rejection to `clients/windows/src/keys.rs` dispatch. | Python (integrity), Rust |

## Strict `pending_python.json` / `pending_swift.json` / `pending_rust.json` Discipline

Following the same bidirectional differential invariant as `clients/brain/gate/tests/pending_rust.json`:

1. **Fixture is the source of truth**: Every fixture encodes the target contract behavior from `docs/design/client-contract.md`, never bug-compatibility workarounds.
2. **Unlisted divergences fail immediately**: Any case not listed in `pending_<lang>.json` must match the fixture's expected output.
3. **Listed pending entries must still diverge**: Every entry in `pending_<lang>.json` must reference an existing `(suite, id)` case **and** must currently produce a diverging result. As soon as a PR fixes the behavior so the case passes, the contract test fails with a reminder to delete the resolved entry from `pending_<lang>.json`.
4. **Referential integrity**: `tests/test_client_contract.py`, `ClientContractTests.swift`, and `client_contract.rs` all verify that `pending_python.json`, `pending_swift.json`, and `pending_rust.json` contain no duplicate `(suite, id)` pairs and no unknown suite or case IDs.

## Running Verification

- **Swift (`FreefallCoreTests`)**:
  ```bash
  app/scripts/test.sh --filter ClientContractTests
  ```
- **Rust (`freefall-client-core`)**:
  ```bash
  cargo test --manifest-path clients/Cargo.toml -p freefall-client-core --test client_contract
  ```
- **Python (`pytest`)**:
  ```bash
  pytest tests/test_client_contract.py -v
  ```
