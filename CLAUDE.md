# StarDive AI Entrypoint (Claude / Coding Agents)

Before reading or editing code in this repository, read these three authoritative sources in order:

1. [`AGENTS.md`](AGENTS.md) — architecture ownership, execution modes (`drive` default, `background`), safety boundaries, and verification commands.
2. [`docs/design/client-contract.md`](docs/design/client-contract.md) — **mandatory Brain↔Client contract** governing shared Python brain, macOS Swift client, and Windows/Linux Rust client.
3. [`protocol/client-contract/parity_matrix.json`](protocol/client-contract/parity_matrix.json) — **bidirectional macOS ↔ Windows capability & security ledger (Scheme A)**.

## Non-Negotiable Rules

- **Contract-as-You-Build (开发期同步写入契约)**: Whenever adding, modifying, or fixing any cross-platform capability, OS app/URL/folder `open` rule, OS input synthesis fidelity invariant (hardware keycodes/scancodes), UI/VFX parity rule, or diagnostic observability field, **write the invariant directly into `docs/design/client-contract.md`, `protocol/client-contract/parity_matrix.json`, shared JSON fixtures, and `scripts/ci/check_contract_guard.py` in the SAME PR during development** — never defer it as a follow-up audit.
- **Bidirectional Parity**: Neither macOS nor Windows may drift from the other. If you add or alter a product capability, UX behavior, safety gate, or security hardening on one platform, either implement both platforms or explicitly register the opposite platform as `"pending"` (with `"reason"` and `"tracking"`) in `protocol/client-contract/parity_matrix.json`.
- **Single Brain Policy**: Never add new `session.platform == "windows"` / `sys.platform` policy forks in `src/freefall/{server,live,safety,brain}/` (enforced by `protocol/client-contract/platform_forks_allowlist.json`).
- **Canonical Error Codes & Constants**: Every wire error string emitted in Swift or Rust must be registered in `protocol/client-contract/error_codes.json`, `protocol/freefall-protocol.v1.json`, and `src/freefall/live/seed_trace.py`. All shared constants must match `platform_params.json` and `budget_params.json`.
- **Canonical Naming & Mode**: Use `StarDive` everywhere (`docs/adr/0004-stardive-naming.md`); default mode is `drive` (`docs/adr/0003-two-mode-execution.md`).
- **Mandatory Local Checks**: Before opening any PR touching protocol, brain, macOS, or Windows code, run the contract suites in [`protocol/client-contract/README.md`](protocol/client-contract/README.md): `.venv/bin/python -m pytest tests/test_client_contract.py`, `app/scripts/test.sh --filter ClientContract` (macOS), and `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-client-core --test client_contract`.
