# StarDive command-line client for Windows

For voice control on Windows, see the [desktop app on main](windows-app/README.md).
For cross-platform behavioral rules and bidirectional macOS ↔ Windows parity, see [`docs/design/client-contract.md`](../docs/design/client-contract.md) and [`protocol/client-contract/parity_matrix.json`](../protocol/client-contract/parity_matrix.json) (run the contract suites in [`protocol/client-contract/README.md`](../protocol/client-contract/README.md)).

Rust workspace: `core` (shared, OS-neutral) and `windows`. The macOS app is the Swift package in `app/`. Cargo package names keep the upstream prefix. Built executables use the StarDive name.

```
make test-clients       # every Rust test, plus end-to-end runs against the real brain with the fake model
make test-windows       # Windows crate only
make check-windows      # type-check the real Windows backends from any OS (needs the msvc target in rustup)
make build-clients      # release binaries
```

The Windows client's real backends, its fixture app, end-to-end test and MSI
packaging: [windows/README.md](windows/README.md).

Every test runs on any OS: the OS seams (`core/src/backend.rs`: capture,
accessibility, input, process identity) have fakes (`core/src/fakes.rs`) that
never capture the real screen or touch the real pointer or keyboard. The
end-to-end tests start the brain with the scripted fake model
(`scripts/fake_brain.py`, loopback only, no key) when `FREEFALL_PYTHON` points
at a Python with the brain installed; `make test-clients` sets it.

Try the client against a local brain, with the fakes:

```
cargo run --manifest-path clients/Cargo.toml -p freefall-windows --bin stardive-windows -- --fake --text "find the search button"
```

Modes: `drive` (the default; foreground input on the shared screen) and `background` (non-stealing input where supported). Capture is strictly single-screen only. Use `--fake` for simulated capture/input in `drive` mode without touching the real desktop.

With `--text`, the Windows client waits up to 30 seconds for the task by
default. A local vision model can take longer to read the first frame. Set
`--seconds 120` on the client to allow two minutes for the task. This is
separate from the brain's model request timeout. A client timeout does not
tell you which actions already ran. Check before repeating a task.

## Shared client behavior

`--fake` simulates the desktop. Self-built MSIs accept a local model or
provider key without a Raixis login. For example, set
`FREEFALL_PROVIDER=ollama:qwen3-vl:4b-instruct` after starting Ollama and
loading that model. Official packages require a Raixis login. The release
workflow builds all installers with `STARDIVE_EDITION=official`.

Hosted services (public #1250): the brain the Windows client starts by itself
keeps the shell's keys but runs with `serve --only-named-hosted`, so the
safety check and speech-to-text use a hosted model only when you named one
(`decider` / `stt` in the config file, `FREEFALL_DECIDER` / `FREEFALL_STT`,
`--decider` / `--stt`). The client prints at the start of every run which
hosted services the brain sends the screen, text or audio to, from its
`session.created`; a job an older brain does not report is printed as
"an unknown service". `stardive-brain.cmd` run by hand does not add the flag.

For a connection check, omit both `--text` and `--stay`. The client prints
"connected, no screen sent" and exits without opening a capture backend.
`--stay 0` has the same effect as omitting `--stay`.

With `--text` or a positive `--stay` duration, a real run names the hosted
services and any remote brain before sending the first frame. Remembering the
recipients does not save a screen selection.

The client asks you to press Enter unless you already accepted these
recipients or passed `--yes`. If it needs to ask and has no terminal, it
sends no frame. After acceptance it prints what is shared and how to stop.
Acceptance is kept per recipient in `%USERPROFILE%\.stardive\client-consent.json`
(`~/.stardive/client-consent.json` on Unix), and a run that names a service
not accepted yet asks again, as the Mac app's disclosure does. `--fake` uses
synthetic frames and skips the prompt.

Owner proof: a launcher that starts the brain (`stardive.cmd`, the Windows
client's own start) gives it a fresh 32-byte token in `FREEFALL_OWNER_TOKEN`,
and the client the same token with `FREEFALL_OWNER_BRAIN` naming that brain's
URL. The client proves the token with HMAC-SHA256 over a fresh nonce in
`session.create` and stops with "brain not verified" before any frame unless
the brain proves it back in `session.created` (the Mac app's handshake,
`core/src/owner.rs`). A brain the launch did not start is used but named:
"brain not verified: this launch did not start the brain". The Windows client
starts its brain on the next free port when another program (not a StarDive
brain) holds the asked one. `FREEFALL_OWNER_BRAIN` names the brain the token
is for, so a token in the environment is never offered to a brain at another
address. Until the proof matches, the client acts on nothing the brain sends.
A brain started with a token serves only the StarDive that started it, so a
second launch while it runs (a second Start menu entry or terminal run) is
refused: the client says another StarDive is running and to close it first,
and exits 3.

Dependencies are pinned exactly in `Cargo.toml` and fixed with checksums in
`Cargo.lock`; build with `--locked`. Add one only pinned, with a reason.
