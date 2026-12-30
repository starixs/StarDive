## What and why

<!-- One or two sentences. Link the issue it closes (Fixes #NNN). -->

## Related work

<!-- Link any related issues or PRs, especially overlapping ones.
     If another PR does part of this, say so here so it is not duplicated. -->

## How it was tested

<!-- What you ran and on which platform (macOS / Windows / Linux).
     Note anything you could not test. CI runs the same checks. -->

## Contract & Bidirectional Parity (macOS ↔ Windows)

<!-- Required whenever touching protocol, brain, safety, security, or macOS/Windows client behavior.
     Contract-as-You-Build: write any new/modified cross-platform capability, OS app/URL/folder `open` rule,
     OS input synthesis fidelity invariant (hardware keycodes/scancodes), UI/VFX parity rule, or diagnostic
     observability field directly into docs/design/client-contract.md, protocol/client-contract/parity_matrix.json,
     shared JSON fixtures, and scripts/ci/check_contract_guard.py in THIS SAME PR — never defer to a follow-up audit.
     If a PR touches contracted files purely for internal refactoring without contract or cross-platform impact,
     uncomment and complete the structured declaration lines below (at least 10 chars of concrete reason):
     Contract-Impact: none — <why no contract/fixture change is needed>
     Parity-Impact: none — <why macOS/Windows parity is unaffected>
-->

## Checklist

- [ ] **Contract-as-You-Build**: Any added/modified/fixed cross-platform capability, `open` rule, OS input synthesis fidelity invariant (hardware keycodes/scancodes), UI/VFX parity rule, or diagnostic observability field is written into `docs/design/client-contract.md`, `protocol/client-contract/parity_matrix.json`, shared JSON fixtures, and `scripts/ci/check_contract_guard.py` in this same PR (never deferred).
- [ ] Cross-platform contract suites pass locally (`pytest tests/test_client_contract.py`, Swift `ClientContract`, Rust `client_contract`; `docs/design/client-contract.md` and `protocol/client-contract/` updated if behavior/errors/constants changed).
- [ ] **Bidirectional Parity (Scheme A)**: macOS and Windows stay aligned, or any temporary single-platform gap is explicitly registered in `protocol/client-contract/parity_matrix.json` with `reason` and `tracking`.
- [ ] `make ci` passes on my machine (CI runs the same checks; see CONTRIBUTING.md).
- [ ] Tests cover the change, offline: fake provider, synthetic frames, no network, no real input.
- [ ] No new dependency, or it is pinned to an exact version and the reason is in the PR.
- [ ] No new network endpoint, telemetry or hosted service; anything local listens on loopback only.
- [ ] Safety rules hold: Esc twice stops everything, secure text fields are never read,
      sends, deletes, purchases, payments and credentials still ask first, and read-only screens never accept input.
- [ ] Docs updated for anything a user or contributor will notice.
