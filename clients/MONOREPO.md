# Freefall repository layout and the Windows and Linux clients

Freefall has one brain and one client per OS. The brain (Python) plans. Each
client captures the screen, reads accessibility, and acts. They speak one
protocol, written down in `protocol/` and governed by
[`docs/design/client-contract.md`](../docs/design/client-contract.md) and
[`protocol/client-contract/parity_matrix.json`](../protocol/client-contract/parity_matrix.json)
(bidirectional macOS ↔ Windows parity; see [`protocol/client-contract/README.md`](../protocol/client-contract/README.md)).

## Layout

```
src/freefall/          Python brain
tests/                     brain tests
app/                       macOS client (Swift app, headless client, FixtureApp)
clients/
  protocol/                Rust: the wire contract (events, envelope, payloads) for clients and the Rust brain
  core/                    Rust: session, safety, privacy, fakes (Windows and Linux); re-exports protocol
  brain/pycompat/          Rust brain: how Python's str and re read text (generated tables, pattern translator)
  brain/gate/              Rust brain, phase 1: the safety gate's deny and key-combination rules
  brain/lines/             Rust brain, phase 2a: the command line grammar, key names and draw lines
  windows/                 Rust: Windows backends and the freefall-windows binary
  linux/                   Rust: Linux backends and the freefall-linux binary
  scripts/fake_brain.py    the real brain with the scripted fake model, for client tests
  Cargo.toml, Cargo.lock   Rust workspace, every dependency pinned
protocol/
  freefall-protocol.v1.json   the protocol as JSON Schema (2020-12)
  README.md
pyproject.toml             builds the brain
Makefile                   one target per part
```

The brain and the macOS client will later move to `brain/` and
`clients/macos/`.

## Build and test

| Part | Build | Test |
|---|---|---|
| Brain | `make venv` | `make test-brain` |
| macOS client | `make app` | `make test-macos` |
| Windows client | `make build-clients` | `make test-windows`; `make check-windows` type-checks the real backends from any OS |
| Linux client | `make build-clients`, `make appimage-linux` (Linux) | `make test-linux`, `make check-linux` (type-check for Linux from any OS), `make e2e-linux` (Linux: Xvfb, at-spi2-core, GTK) |
| All Rust clients | | `make test-clients` (adds end-to-end runs against the real brain with the fake model) |
| Protocol | | `make test-protocol` (the spec against the brain, the Swift client and the Rust clients) |
| Everything | | `make test-all` |

Every client test runs on any OS. The OS seams (capture, accessibility,
input, process identity) have fakes that never
capture the real screen or touch the real pointer or keyboard. The Linux
backends themselves are described in `clients/README.md`.

### Try a client offline

`drive` is the default and can send real input. Use both the scripted brain
and the client's `--fake` flag to exercise the session without a provider key,
screen capture or desktop input. For an automated run, `make test-clients`
starts the scripted brain for the [end-to-end tests](core/tests/brain_e2e.rs).

For a manual run, open two terminals at the repository root. In the first,
use the [project Python environment](../CONTRIBUTING.md#setup) to start the
loopback server. Leave it running and note the port it prints.

```sh
python clients/scripts/fake_brain.py --data-dir .scratch/fake-brain
```

In the second terminal, replace `PORT` with that number. Select the client
binary explicitly because the package also builds a fixture and an overlay.

```sh
cargo run --locked --manifest-path clients/Cargo.toml -p freefall-windows --bin stardive-windows -- --fake --brain ws://127.0.0.1:PORT/v1/session
```

The connection check prints a session ID and `connected, no screen sent`.
The client reports `brain not verified` because you started the server
separately. To exercise the confirmation path, run the same command again
with `--text "show me a dry run"` appended. The scripted demo reaches a
typing request with unknown focus. The headless client declines it, so
`task stopped` and exit code 1 are expected. Keep confirmations enabled.

Close the first terminal's standard input to stop the server (Ctrl+D on
Unix, Ctrl+Z then Enter on Windows).

## Why Rust for Windows and Linux

- It supports monitor capture (Windows.Graphics.Capture, X11 or the
  ScreenCast portal), accessibility and native input on both platforms.
- Every dependency stays pinned exactly: `=x.y.z` in Cargo.toml, checksums in
  Cargo.lock, `--locked` everywhere.
- All client logic is tested with fakes on any OS. Each OS ships one binary.
- A client that posts input benefits from memory safety.

The brain stays Python and ships inside each installer.

## Rules every client keeps

- Capture is limited to one screen. Other windows visible on that screen
  can appear in the captured image. Move sensitive content off it before
  sharing. See the [protocol](../protocol/README.md).
- Both clients support foreground `drive`. [Windows](windows/README.md)
  also supports `background` on real backends with an owner-verified brain.
  [Linux](README.md) and `--fake` runs use `drive` only.
- Secure text fields and everything under them are never read or listed.
- Esc twice stops everything. A client without UI denies every confirmation.
- `session.create` names the client's `platform` (macos, windows, linux), so
  the brain plans ctrl shortcuts on Windows and Linux.
- The brain listens on loopback only.

## Help wanted: first tasks

Windows: all six steps below are built (`clients/windows/README.md`). The
Windows API code type-checks from any OS and runs on the `windows-latest`
CI runner; reports from real Windows machines are welcome.

Windows, in order:

1. Process identity (OpenProcess plus GetProcessTimes) and the top-level
   window list (visible, not cloaked).
2. Capture the shared monitor with Windows.Graphics.Capture, D3D11 readback and JPEG.
3. Accessibility with UI Automation on the target's windows, one cache
   request, then `uia::to_ax`.
4. Act without the pointer: InvokePattern, ValuePattern, SetFocus.
5. Drive mode only: `keys::records` to SendInput, refused while the user holds
   a modifier; low-level hooks for Esc twice and user takeover.
6. A Win32 fixture app with an end-to-end test, then an MSI with the brain.

Linux, in order (all six are built; the end-to-end job is their first run on
real Linux, see `clients/README.md`):

1. X11: the window list (`_NET_WM_PID` plus the /proc start time) and
   root-window capture cropped to the selected monitor.
2. Accessibility over AT-SPI, then `atspi::to_ax`.
3. XTest input scoped to the shared monitor.
4. Wayland: the ScreenCast portal (single monitor source) with PipeWire,
   and the RemoteDesktop portal for drive mode.
5. Esc twice: XInput2 on X11, the GlobalShortcuts portal on Wayland.
6. An end-to-end test with Xvfb, at-spi2-core and a GTK fixture app, then an
   AppImage with the brain.

## Credit

The Windows key and pointer mapping (`clients/windows/src/keys.rs`) is ported
from the Windows port in the aievolutionpl/Voice-control-agent fork
(`src/freefall/act/windows.py`, MIT,
https://github.com/aievolutionpl/Voice-control-agent/blob/main/LICENSE).
