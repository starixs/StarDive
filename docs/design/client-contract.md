# StarDive Brain↔Client Contract Specification

> Baseline: `origin/main` @ `dcec4cbd` (Bidirectional macOS ↔ Windows Contract v2).
> Wire schema: [`protocol/freefall-protocol.v1.json`](../../protocol/freefall-protocol.v1.json) (v1).
> Executable fixtures & parity ledger: [`protocol/client-contract/`](../../protocol/client-contract/README.md).
> Local checks: `pytest tests/test_client_contract.py` · `app/scripts/test.sh --filter ClientContract` · `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-client-core --test client_contract`.

---

## 1. Architectural Invariants & Golden Rules

### 1.1 Bidirectional Dual-Client Parity ("Neither macOS nor Windows May Drift")

StarDive maintains two native desktop clients against one shared Python brain:

- **macOS Client (Swift)**: `app/Sources/FreefallCore` + `FreefallClient` + `FreefallApp`.
- **Windows Client (Rust)**: `clients/core` + `clients/windows` + `clients/windows-app` (with `clients/core` shared across Windows and Linux).
- **Shared Brain (Python)**: `src/freefall/` (`server/`, `live/`, `brain/`, `act/`, `safety/`).

Source files are **not** ported line-by-line across Swift and Rust. Instead, **macOS and Windows are bidirectionally bound across four boundaries** — neither Windows may fall behind macOS, nor may macOS ship product decisions or security hardenings disconnected from Windows:

1. **Single Brain Policy, Data-Driven OS Adaptations**: Prompts, planning, retry/recovery, safety decisions, stopping policy, task budgets, and user-facing copy live once in the shared Python brain. Feature routing branches on negotiated `session.create.capabilities` (for example, `direct_live_client` is unified on `"seed.direct"`), while legitimate OS adaptations (keyboard modifier conventions, Windows Drive typing chunk limits, OS permission prose, `open_app` foreground checks) are keyed on `session.platform` and tracked under [`platform_forks_allowlist.json`](../../protocol/client-contract/platform_forks_allowlist.json).
2. **Wire, Planning & Safety Contract**: Command DSL, event planning (`plan_cases.json`), execution receipts (`computer.command.results` XOR `computer.input.nack`), canonical error codes (`error_codes.json`), zero-delivery semantics, Gate 1–4 rules (`gate1_cases.json`, `ax_guard_cases.json`), `InputArbiter` (`arbiter_cases.json`), `client.state` wire shapes (`client_state_cases.json`), and shared constants (`platform_params.json`, `budget_params.json`) are mechanically enforced across Python, Swift, and Rust.
3. **Symmetric Product UX & Security Baseline (`parity_matrix.json`)**: Agent Island, Corner Answer, verbal confirmation handoff, decoupled Mute/Stop/Double-Esc, multi-window password masking, Gate 4 AX/UIA context, endpoint integrity, sleep/lock stop, stdin secret transport, and external-control approval are tracked bidirectionally in [`parity_matrix.json`](../../protocol/client-contract/parity_matrix.json). Under **Scheme A**, a single-platform PR touching product/safety/security surfaces must either ship both platforms or explicitly register the opposite platform as `"pending"` with `"reason"` and `"tracking"`.
4. **Canonical Naming & Default Mode (`ADR 0003`, `ADR 0004`)**: User-facing docs, prompts, and code use `StarDive` exclusively (no banned legacy brand identity) and accurately document `drive` as the default mode (`x-default-mode: "drive"`).
5. **Contract-as-You-Build (开发期同步写入契约)**: Whenever adding, modifying, or fixing any cross-platform capability, OS app/URL/folder `open` resolution rule, OS input synthesis fidelity invariant (hardware keycodes/scancodes), UI/VFX parity rule, or diagnostic observability field, **write the invariant directly into `docs/design/client-contract.md`, `protocol/client-contract/parity_matrix.json`, shared JSON fixtures, and `scripts/ci/check_contract_guard.py` in the SAME PR during development** — never defer it as a follow-up audit.

### 1.2 Fact-Only Client Principle & Task Budget (`R-PROD-02..04`)

- **Clients execute and report facts**: A native client validates local safety gates, dispatches OS/accessibility actions, and reports objective facts in `observed` (channel `via`, posted event count `posted`, coordinates, readback status).
- **Policy belongs to the brain**:
  - **Retries & task termination**: Clients must not abort tasks over heuristic policy checks (disabled button state in foreground Drive, multi-window `open` ambiguity, slow app foregrounding, or 1 px cursor jitter).
  - **Single configurable per-task token budget (`budget_params.json`)**: Long-running task termination is governed solely by the brain's configurable per-task token budget: **default `0` (unlimited)**, selectable UI presets **`0 (unlimited) / 1,000,000 (1M) / 2,000,000 (2M) / 5,000,000 (5M)`**, with fixed step (`live_max_steps = 0`) and wall-clock (`live_max_seconds = 0.0`) hard caps retired and objective stall circuit-breakers retained. Soft checkpoints (`live_checkpoint_tokens = 0`, `live_checkpoint_seconds = 0.0`) are **off by default** so "Unlimited" is never inverted below `2M`/`5M` or silently paused at 15 minutes; clients enforce **zero** task-level wall-clock timeouts.
  - **Terminal-only frontend feedback (`error_feedback_cases.json`)**: Clients never invent or rewrite user-facing error prose via substring matching (`CompanionNotice.taskFeedback`, `AppState.localizeLiveError`, `classifyProblem`, and `friendly_problem` are all retired). The brain supplies structured `terminal`, `task_id`, and `category` on `error` events (and `error_code` / `error_category` on `live.state`). User-facing Corner Answer alerts appear **if and only if** `terminal` is true (or an unflagged legacy error ends in a stopped task); non-terminal step errors or automatic retries stay silent on the Island/Corner Answer and are recorded only in logs, task history, and diagnostics. Changing error prose wording or language for the same structured code/category must never alter display or routing decisions.

### 1.3 Single-Screen-Only Isolation (`#801`–`#806`)

- **At most one shared display**: `session.create.displays` contains at most 1 selected display (`maxItems: 1`). Linked multi-display mosaics do not exist.
- **No single-app / single-window capture**: `capture="app"`, `target_app`, `ax.elements`, `input.single_window`, `input.private_click`, and `input.bound_type` are permanently removed and rejected by `freefall-protocol.v1.json`.
- **Two execution modes only**: `drive` (foreground physical input with takeover arbitration, **default**) and `background` (non-intrusive background dispatch).
- **Strict cross-display isolation**: Unshared displays are completely invisible to the brain. When the cursor leaves the shared display, `client.state.pointer` is `null` or omitted; when the frontmost window sits on an unshared display, `frontmost_app`, `frontmost_bundle`, and `ax_focus` are `null` or omitted, and pointer dispatch outside the shared display bounds is refused before posting.

---

## 2. Wire Command & Receipt Contract (`R-RCPT`, `R-ERR`)

### 2.1 Single Terminal Receipt (`R-RCPT-01`, `R-SESS-08`)

Every command `cmd_id` in `computer.commands` has **at most one** terminal wire outcome:

- Either one `CommandResult` entry in `computer.command.results`, **XOR**
- Listing `cmd_id` in `computer.input.nack.cmd_ids` (`scope ∈ {"user-input", "escape", "permission"}`).

A client **must never** emit both `computer.input.nack` and a `CommandResult` for the same `cmd_id`. Duplicate `cmd_id`s are ignored without re-execution or duplicate receipts. Brain-initiated `cancel_actions` drops unstarted queued commands silently without emitting NACK or `bad_command`.

### 2.2 Delivery Fact Model & `observed` (`R-RCPT-02..09`)

1. **Mandatory `observed.via`**: Every `CommandResult` (`ok: true` and `ok: false`) must include `observed` with `observed.via` from the canonical 14-channel set (enforced directly in `freefall-protocol.v1.json` `CommandResult.observed.via`, matched 1:1 with `x-observed-via` and `seed_trace.CHANNELS`):
   `none`, `noop`, `overlay`, `hid-events`, `pid-events`, `ax-press`, `ax-focus`, `ax-insert`, `ax-value`, `ax-confirm`, `ax-select-all`, `ax-read`, `workspace`, `clipboard`. Windows native `open` emits canonical `{"via": "workspace", "open": "app", "opened_app": <name>}` (the brain reader temporarily retains compatibility with legacy `"windows-app"` during transition and normalizes it to `"workspace"` in traces). Contradictory zero-delivery receipts (`via: "none"` with non-`"0"` `posted`) are rejected by the wire schema.
2. **Zero Delivery (`not_executed`, `R-RCPT-02..03`)**:
   - Non-confirm refusals where **zero** OS/AX events were dispatched prove zero delivery via `observed.via == "none"` with `observed.posted` either `"0"` or omitted (never non-zero).
   - **`local_ax_guard_confirm` exception (`R-RCPT-09`)**: Gate 4 confirmation handoff **must** include explicit `"posted": "0"` alongside `confirm_token` and `confirm_summary`. A receipt omitting `"posted": "0"` is never trusted as unexecuted.
3. **Partial Delivery (`R-RCPT-04..05`)**: When $\ge 1$ OS/AX events were posted before failure or target loss, `ok: false` reports the actual channel in `observed.via`, the count in `observed.posted` (`"<N>"` or `"unknown"`), and `at` equal to the session clock instant right before the first posted OS event (or mouse-up instant for `drag`).
4. **Collateral Queue Flush (`R-RCPT-08`)**: When a direct-review action fails, returns `effect_unknown`, or a close/quit chord fails, remaining queued commands in the batch are aborted without dispatch and reported individually as `stale_target` with zero-delivery `observed`.
5. **Privacy & Fact Hygiene (`R-RCPT-06`)**: `observed` contains only structural facts. Raw control text values and localized human sentences never cross the wire in `observed` or `error`.

### 2.3 Canonical Error Code Catalog (`R-ERR-01..13`)

Wire `error` strings follow `<code>` or `<code>: <ascii_detail>`, where `<code>` is a stable `snake_case` identifier listed in [`error_codes.json`](../../protocol/client-contract/error_codes.json). Every client/shared code is registered identically across `error_codes.json`, `freefall-protocol.v1.json` (`x-client-errors`), and `seed_trace.ERRORS`, and statically scanned across Swift and Rust sources.

| Category | Canonical Code(s) | Delivery | Contract Rule |
| --- | --- | --- | --- |
| Gate 1 temporal / epoch / cooldown | `stale_context` | Zero | `effective_ts < last_interrupt_ts`, `epoch < min_accepted_epoch`, invalid timestamp/epoch, physical takeover cooldown (`0.45 s`), or cancelled `wait`. |
| Gate 2 read-only & mode | `readonly_mode`, `read_only_display`, `mode_unavailable` | Zero | `readonly_mode` blocks mutating + `move`/`release`. Stopped session or `cmd.mode != session.mode` returns `mode_unavailable` (never `bad_command`). |
| Sleep / display unavailable (`R-LIFE-01`) | `screen_unavailable` | Zero | Display is asleep, locked, or unavailable; late commands are refused with `via: "none"` (and `posted: "0"` preferred) on both macOS and Windows. |
| Gate 3 & frame / target freshness | `stale_target`, `strategy_frame_advanced` | Zero (usual) | Local `64×64` ROI mutated, `1500 ms` frame age mutated, explicit `frame_seq` evicted from ring, display/surface changed, `confirm_token` mismatch/expiry, or `secure_input_active`. |
| Gate 4 confirmation handoff | `local_ax_guard_confirm`, `local_ax_guard_cancelled`, `local_ax_guard_timeout` | Zero (`posted: "0"`) | `local_ax_guard_confirm` includes explicit `"posted": "0"`, single-use `confirm_token`, and `confirm_summary`. Token never persisted to disk logs. |
| Frame mapping | `no_frame_mapping` | Zero | Coordinate or element command lacks any frame mapping. Pure keyboard commands (`press`, `type`, `hold`, `release`) do not require `frame_seq`; an explicit evicted `frame_seq` returns `stale_target`. |
| Scope & target binding | `off_target_window`, `off_target_app`, `off_target_element`, `no_target_app`, `target_not_front`, `target_changed`, `opened_app_not_at_target`, `background_focus` | Zero (`target_changed` partial mid-type) | Shared display boundary, Background target binding, or element ownership checks. Foreground Drive pixel clicks never fail for child-HWND hover shifts or `0 px` landing checks. |
| AX / element verification | `element_disabled`, `ax_focus_failed`, `focus_unverified`, `selection_unverified`, `replacement_unverified`, `insertion_unverified`, `press_unverified` | Zero or Partial | **`element_disabled` applies only to AX/UIA action paths** (never foreground Drive pixel clicks). |
| Close / quit uncertainty | `effect_unknown` | Partial | Close/quit chord posted, but process/window exit could not be confirmed (`observed.quit = "unverified"`). |
| App / URL / folder launch | `open_not_found`, `open_needs_location`, `open_invalid_url`, `open_scheme_refused`, `open_unavailable`, `ambiguous_app`, `unsupported_app`, `open_failed`, `open_timeout` | Zero (`open_timeout` unknown/partial) | Lookup, capability, or OS launch failures only. Multi-window or slow foregrounding is not a client error (`R-ERR-08`). |
| OS permission / UIPI / physical modifier | `post_permission_denied`, `event_creation_failed`, `user_modifier_held` | Zero or Partial | Accessibility permission missing, UIPI/secure-desktop block, or user physically holding a non-exempt modifier key in Drive. Reported per step without killing the session. |
| Clipboard & overlay | `copy_failed`, `draw_paused`, `draw_secure_field`, `draw_limit` | Zero | `copy X Y W H` writes brain-cut `cmd.image.png` directly to the OS clipboard (falling back to retained frame crop when `image` is omitted) and reports zero-delivery `copy_failed` on failure. |
| Grammar & safety chord refusal | `bad_command` | Zero | Malformed DSL line, out-of-bounds frame coordinates, OS-critical session chords, typing while agent shortcut modifier is held, or split close chords. |

---

## 3. Command DSL, Key Normalization & Event Planning (`R-CMD`, `R-PLAN`)

### 3.1 Canonical Line Grammar (`R-CMD-01..06`, `R-CMD-13..21`)

- **Verbs**: `move`, `click`, `double`, `drag` (2-point or multi-point polyline up to `40` points), `scroll`, `type`, `press`, `hold`, `release`, `wait`, `open`, `copy`, `inspect`, `point`, `say`, `done`, `note`, `task`, `focus`, plus overlay drawing verbs.
- **Numbers & Bounds**: Decimal numbers within `Int32` rounded half-to-even (`round_ties_even`). Frame-pixel coordinates outside `[0, width) × [0, height)` are rejected with zero delivery (`bad_command`).
- **Strings & Limits**: `type` length `1..=2000` chars (`MAX_TYPE_CHARS = 2000`); `open` length `1..=200` printable chars; `wait` `0..=10000` ms (`MAX_WAIT_MS = 10000`).

### 3.2 Key Normalization & Chords (`R-CMD-07..12`, `R-CMD-16..18`)

Shared test cases live in [`keys_cases.json`](../../protocol/client-contract/keys_cases.json).

1. **Delete vs ForwardDelete Invariant (`R-CMD-09`)**:
   - `delete`, `backspace`, and `bksp` normalize to `"delete"` (Backspace: macOS `51`, Windows `VK_BACK 0x08`).
   - `forwarddelete` and `del` normalize to `"forwarddelete"` (Forward Delete: macOS `117`, Windows `VK_DELETE 0x2E`).
2. **Canonical Modifiers & Aliases (`R-CMD-08..11`)**: `command`/`meta`/`super`/`win`/`⌘` → `"cmd"` (clients never swap `cmd` ↔ `control`); `ctrl`/`ctl`/`⌃` → `"control"`; `alt`/`opt`/`⌥` → `"option"`; `⇧` → `"shift"`; `enter`/`ret`/`↩` → `"return"`; `esc` → `"escape"`; `plus` → `"+"`. Unknown keys (including platform-unsupported keys like `fn` on Windows) must fail with canonical `bad_command`, never raw unprefixed prose.
3. **Close & Session Chords (`R-CMD-16..18`)**: Splitting a close chord across `hold` + `press` is rejected (`bad_command: use a single close chord`); OS-critical session chords are unconditionally refused; typing while holding `cmd`/`control` (and `option`/`Alt` on Windows) is refused.

### 3.3 Event Planning, Adaptive/Polyline Drag & `platform_params.json` (`R-PLAN-01..11`)

Shared test cases live in [`plan_cases.json`](../../protocol/client-contract/plan_cases.json); every parameter in [`platform_params.json`](../../protocol/client-contract/platform_params.json) is live-asserted across runners:

- **Pixel Mapping (`R-PLAN-09`)**: Frame pixel `(px, py)` maps to pixel center `(region.x + (px + 0.5) * sx, region.y + (py + 0.5) * sy)`.
- **Click & Double (`R-PLAN-01..02`)**: `mouse_move(x, y)`, followed by `(mouse_down, mouse_up) × count`.
- **Adaptive 2-Point & Polyline Drag (`R-PLAN-03`)**:
  - `mouse_move(start)`, `mouse_down(left)`, `sleep(50 ms drive / 17 ms background)`.
  - **2-point drag**: `steps = clamp(floor(hypot(dx, dy) / 24), 8, 32)` (evaluated in consistent density-independent units); step sleep `12 ms` when `steps == 8` in Drive, `8 ms` when `steps > 8` or in Background.
  - **Multi-point polyline drag** (`3..=40` points): `2` linear substeps per segment, each followed by `sleep(8 ms)` in both Drive and Background, ending with `mouse_up(left)` at the final point.
  - **Mode & safety symmetry**: Gate 3 ROI checks, server `stale()` diff checks, and Gate 4 `confirm_token` verification must cover polyline trajectories (closed curves `start == end` must not trigger single-point caret exemption). Both Drive and Background must honor intermediate drag motion or declare explicit capability limits before dispatch.
- **Press Ordering (`R-PLAN-04`)**: Modifiers press down first, main keys press/release, modifiers release in reverse order.
- **Typing UTF-16 & CRLF (`R-PLAN-07`)**: UTF-16 chunked planners limit chunks to `20` UTF-16 units and never split a `\r\n` pair across two events (`crlf_pair_atomic: true`).
- **Scroll (`R-PLAN-08`)**: `40` screenshot pixels per wheel line (`120 px` = `3` lines per notch), half-to-even rounding, non-zero sub-line distances clamped to $\pm 1$.
- **Idempotent Hold & Release (`R-PLAN-10..11`)**: Repeating `hold` on an already-held key/button or `release` on an unheld key/button emits zero duplicate events; `release all` releases mouse button first, then keys in reverse order; emergency stop (`let_go`) returns held mouse to press-down point before release. Brain turn-end modifier cleanup must never wipe a pending Gate 4 `confirm_token`.

### 3.4 OS Input Synthesis Fidelity & Sanitized Diagnostic Observability (`CAP-PRIM-04`, `R-PLAN-12`)

- **Real Hardware Keycodes / Scancodes Required**: Foreground Drive keyboard synthesis MUST carry authentic OS hardware keycodes/scancodes alongside virtual keys so Chromium/Electron, WebView2, IMEs, games, and legacy controls receive genuine hardware-equivalent key events:
  - **macOS**: Layout-resolved `CGKeyCode` (`KeyboardLayout.swift` → `EventPoster.swift`).
  - **Windows**: `MapVirtualKeyExW(vk, MAPVK_VK_TO_VSC, layout)` (falling back to `MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)` when `0`, masked to low byte, and then to a static Set-1 scan-code table for standard modifier/control/navigation VKs when the OS mapping returns `0`) populating `KEYBDINPUT.wScan` alongside `wVk` and `KEYEVENTF_EXTENDEDKEY` for every non-Unicode key event (`KeyDown`, `KeyUp`, `release`, `let_go`, and `Typed::Key(VK_RETURN | VK_TAB)`). `KEYEVENTF_UNICODE` events MUST preserve `wVk = 0` and UTF-16 `wScan`.
- **Sanitized Structured Diagnostic Observability**: Clients record secret/PII-free platform-appropriate diagnostics so cross-platform OS failures are pinpointable from logs without leaking user data:
  - **Windows**: Emits structured `drive_keys` (`vk_count`, `nonzero_scan_count`, `extended_count`, `unicode_count`, `fg_class`) on Drive keyboard dispatch and `open_diag` (`code`, `query_kind`, `stage`, `catalog_count`, `has_default_browser`) on `open_not_found`/`ambiguous_app` to stderr and a dedicated size-capped `desktop-input.log` (never containing typed text, key characters, raw user queries, URLs, file paths, or secrets), plus sanitized `open_diag` lines in `session.rs` `self.log`.
  - **macOS**: Emits sanitized platform-appropriate diagnostics (`ClientLogs` / `DiagnosticReport` status & error codes without raw user text, queries, URLs, or secrets; macOS does not emit Win32-specific `fg_class`/`vk_count` fields).

### 3.5 Symmetric Multi-ID App / URL / Folder Open Resolution (`CAP-OPEN-01`, `R-OPEN-01..06`)

Shared test cases live in [`open_resolution.json`](../../protocol/client-contract/open_resolution.json) and are executed across Python, Swift (macOS), and Rust (Windows):

- **Live OS Metadata Only (Zero Hardcoded Third-Party Brand Aliases)**: All application identities come strictly from live OS and software self-reported metadata (`Info.plist`, `InfoPlist.strings`, `NSWorkspace` default HTTP(S) handler, running applications on macOS; `shell:AppsFolder`, Registry `App Paths`, MSIX `AppxManifest.xml` + `mrm_pri2` multi-locale PRI resources across main/split language packages and `pris/resources.*.pri` with `SHLoadIndirectString` fallback, official `<AppExecutionAlias>` and `App Paths` alias stems, multi-locale PE `ProductName`/`FileDescription`, `http\UserChoice` default browser, `StartMenuInternet` registered browsers, and visible running desktop windows on Windows).
- **Mode Scope (`R-OPEN-01`)**: macOS supports `open` in both `drive` and `background` modes; Windows native `open` (`input.open_app`) is gated to foreground `Mode::Drive` (matching `session.create` capability advertisement and returning `bad_command` in `Mode::Background`).
- **Live planner handoff**: When the shared brain offers the app-only Live `open` command, it must request it as a standalone action. Wait for fresh evidence of the target before dependent input. An unknown outcome must never trigger an automatic retry in the same request. A new explicit request and a confirmed zero-delivery refusal are distinct from an unknown outcome.
- **Strict Tier Priority (`Identity` > `Localized`) & Fail-Closed Ties**:
  - **`Identity` tier**: System default browser queries (`浏览器`, `browser`, `默认浏览器`, `系统默认浏览器`, `default browser`, trimmed and case-insensitive on both macOS and Windows), exact AUMID or clean package prefix (`short_package_name`), exact macOS bundle identifier, exact `.exe`/`.app` filename or stem, official MSIX `<AppExecutionAlias>` / Registry `App Paths` alias stems (on Windows), and exact multi-locale PE `ProductName` / `Info.plist` `CFBundleDisplayName`/`CFBundleName`. Leading/trailing whitespace is trimmed symmetrically on both macOS and Windows before lookup.
  - **`Localized` tier** (evaluated ONLY when `Identity` has 0 matches): exact localized display name (`shell:AppsFolder` / MSIX multi-locale PRI `AppxManifest.xml` display names / `InfoPlist.strings`) or exact multi-locale PE `FileDescription`.
  - **Fail-Closed Ties**: When `>= 2` distinct apps match at the deciding tier (within the same provenance on Windows, where a single unique `AppsFolder` entry takes precedence over a legacy `App Paths` stub for the same query), resolution MUST fail closed without guessing by enumeration order or falling through from an `Identity` tie to `Localized` (returning `ambiguous_app` on Windows, and failing closed as `nil` → `open_not_found` on macOS). Flags and raw executable paths resolve to `open_not_found`.
- **URL Validation (`http`, `https`, `mailto`)**: Only `http`, `https`, and `mailto` schemes are accepted; single-letter Windows drive paths (`^[A-Za-z]:[\\/]`) are exempted from URL scheme matching across Python, Swift, and Rust so Windows paths are not falsely rejected as unknown URL schemes. Any other scheme fails closed immediately as `open_scheme_refused` without falling through to app lookup; URLs exceeding `200` chars, containing `\`, containing control characters after percent-decoding, containing userinfo/password, having invalid host/port, or carrying `mailto:` query keys outside `subject`/`body` fail closed as `open_invalid_url`. `http`/`https` opens in the verified registered browser last opened by the current active task (scoped strictly to `task.updated` active task ID boundaries on both macOS and Windows, never cleared by recoverable mid-task `let_go()` or populated by out-of-task commands) or else the system default browser; `mailto:` opens via the registered local mail handler with strictly allow-listed compose switches and script/shell host deny-list (or `open_unavailable` when none is eligible).
- **Folders**: Supports well-known user folders symmetrically on both macOS and Windows (`home`, `home folder`, `desktop`, `documents`, `downloads`, `pictures`, `music`, `movies`, `videos`, `public`, plus localized Chinese aliases `主目录`, `用户目录`, `桌面`, `文档`, `下载`, `图片`, `音乐`, `视频`, `公共`, with leading/trailing whitespace trimmed on well-known names) and verified existing plain directories (rejecting `..` traversal, trailing space/dot path segments, symlinks/reparse points on both ancestors and leaf, files, and app packages).
- **Running-Process Fallback**: When installed catalog lookup returns `NotFound`, clients scan visible on-screen non-shell running desktop windows using the same `Identity` > `Localized` + unique-winner rules (`ApplicationNames.running` on macOS; desktop window scan in `win/launch.rs` on Windows).
- **Symmetric Launch Wait, `opened_bundle`, and Foreground State Cadence**: Both macOS (`Executor.performOpen`) and Windows (`win/launch.rs` `OPEN_ACTIVATION_WAIT`) wait up to a unified `5 s` for app activation across all app types (desktop `.exe` and packaged/UWP apps alike), emit `observed.opened_bundle` (`CFBundleIdentifier` on macOS; lowercase executable filename or UWP AUMID on Windows, matching `client.state.frontmost_bundle`) for `open == "app"` receipts, force-publish `client.state` immediately after a successful app open, and keep `client.state` refreshed on a `0.5 s` periodic cadence even while frames are static/throttled so the brain's local `4 s` `_OPEN_APP_OBS_BUDGET_S` confirmation and Instant fast-lane follow one unified path on both platforms.

---

## 4. Safety Gates, Secure-Field Hold & Takeover (`R-G1..G4`, `R-HOLD`, `R-TAKE`)

### 4.1 Five-Gate `FinalReviewGate` (`R-G1`, `R-G2`, `R-G3`, `R-G4`)

Shared cases live in [`gate1_cases.json`](../../protocol/client-contract/gate1_cases.json) and [`ax_guard_cases.json`](../../protocol/client-contract/ax_guard_cases.json):

1. **Gate 1 — Temporal, Epoch & Cooldown Fence (`R-G1-01..07`)**: `effective_ts = min(frame_ts, captured_ts)` (non-finite/negative fails closed); `effective_ts < last_interrupt_ts` or `epoch < min_accepted_epoch` → `stale_context`; physical takeover cooldown `0.45 s` vetoes mutating actions after recording epoch; `advanceEpochFloor()` and `resetEpochForNewLiveRun()` obey exact state transitions; `ink.draw` also passes Gate 1; Gate 1 re-runs (`recordEpoch: false`) after Gate 4 AX reads.
2. **Gate 2 — Read-Only, Mode & Own-UI Boundary (`R-G2-01..07`)**: `readonly_mode` vetoes mutating + `move`/`release`; target display must match the single shared display; **StarDive's own windows (including a repositioned floating Agent Island) are never clicked or typed into** — Drive clicks landing on own floating UI must refuse with zero-delivery `off_target_window` rather than swallowing clicks and returning `ok: true`.
3. **Gate 3 — Local ROI & Frame Freshness (`R-G3-01..11`)**: `64×64` (`radius = 32`) RGB+luma patch check across intermediate frames and post-hover; `1500 ms` stale threshold (`radius = 48`); ring capacity `>= 64`. For post-`mouseMove` re-checks (`R-G3-11`) on standard non-closed-curve clicks, moderate hover-highlight shifts (`16 < Δ <= 48`) are permitted **only when** live AX/UIA control identity at the hovered point matches the pre-move target snapshot; high-risk/post-approval clicks, closed-curve drag endpoints (`start == end`), non-hovered targets, AX/UIA identity mismatches, and high-contrast shifts (`Δ > 48`) veto with `stale_target`.
4. **Gate 4 — High-Risk Semantic Review & `confirm_handoff` (`R-G4-01..19`)**:
   - Evaluates native AX/UIA control metadata — **`role`, `title`, `label`, `value`, `help`, `identifier` (`AXIdentifier` / UIA `AutomationId`), child icon `Text`/`Image` label recovery, `dialog` (including high-risk top-level window title promotion for generic/untitled buttons), and `default_button`** — within `50 ms` normal / `<= 200 ms` sensitive/post-approval budget on **both** macOS and Windows.
   - Plain `Backspace`/`Delete` inside editable text inputs is decided by the brain (`R-G4-07`), never unconditionally blocked by a client-only Gate 4 rule; destructive chords (`Cmd+Delete`, `Shift+ForwardDelete`, `Cmd/Ctrl+Return`) trigger Gate 4 uniformly.
   - Terminal command hard confirmation (`is_terminal_context`) must consume real serialized macOS & Windows `client.state` shapes (`frontmost_app`, `frontmost_bundle` `.exe`/AUMID, `ax_focus.context`), OS command launchers (Run dialog, macOS Spotlight, Windows Start Menu Search, Windows Explorer Address Bar), and Background-mode target app identity (`observed.target_bundle` / `observed.target_app`), verified via [`client_state_cases.json`](../../protocol/client-contract/client_state_cases.json). Long terminal command previews (>240 chars) must keep head + tail with an explicit omitted-character notice rather than silently truncating at 120 chars.
   - `confirm_handoff` mints single-use `cfm_<hex>` (`TTL <= 300 s`), returns `local_ax_guard_confirm` with `observed: {"via": "none", "posted": "0", "confirm_token": ..., "confirm_summary": ...}`, and accepts token retry regardless of whether `confirm_handoff` is omitted or echoed (`<= 2.5 px` tolerance, matching process identity, AX snapshot, and trajectory, zero physical takeover).
5. **Gate 5 — `wait` Elapsed Credit**: Deducts `round(elapsed_credit_ms)` clamped to `[0, wait_ms]`.

### 4.2 Secure-Field Pixel Masking & Full-Frame Hold (`R-HOLD-01..09`)

- **0 ms Pixel Black-Out Mask (Known Bounds)**: Any focused OR visible password/secure text field (across up to `6` scanned visible non-system window owners on the shared display, with cached per-PID retention across focus switches, `R-HOLD-08`) with **known bounding rect(s)** is redacted with a **0 ms pixel black-out mask** before encoding/tile-diffing. Masked frames continue streaming so surrounding UI remains visible without leaking password pixels.
- **0 ms Full-Frame Hold (Unknown / Uncertain / Uncheckable)**: Any password/secure field with **missing/unknown bounds** (empty, non-finite, or unreadable), **uncertain focus** (including AX/UIA unavailable, Accessibility permission missing, probe timeout fail-closed, or newly visible window initial-scan hold), or **hidden/uncheckable web view** triggers an immediate **0 ms full-frame hold** (zero frames sent immediately) + **2.0 s debounced `frames_held`** (`client.state.frames_held` and `frames_held_since`) status reporting, and **omits** `frames_held` / `frames_held_since` (never JSON `null`, per `freefall-protocol.v1.json`) once cleared/recovered.
- **Full-Screen & ROI / `inspect` Parity**: Both full-screen capture and on-demand ROI / `inspect` capture honor these exact `0 ms` mask / `0 ms` hold guarantees before cropping, tiling, or encoding.
- **Bounded Probe & Scan Safeguards (`platform_params.json`)**: Both macOS and Windows bound the single-flight focused-element check (`100 ms` caller wait, `80 ms` OS AX/UIA messaging timeout), cap background multi-window scans (`1500` nodes / `300 ms` deadline, prioritizing web/document subtrees), distinguish absent/unsupported attributes from real AX/UIA failures, and avoid invoking blocking focused probes at 30 FPS local sampling cadence (`250 ms` minimum sample-refresh interval).

### 4.3 Physical Takeover & `InputArbiter` (`R-TAKE-01..23`)

Shared cases live in [`arbiter_cases.json`](../../protocol/client-contract/arbiter_cases.json): self-event `0x05C7_D1FE` filtering, `1.0 s` double-Esc kill switch, busy takeover (`sensitive` 2/0.25s, `standard` 3/0.25s, `assistive` 3/0.50s >= 48 pt), exempt shortcuts (`LeftShift+Z`/`LeftShift+X`), and symmetric own-island drag exemption on both macOS and Windows.

---

## 5. Session Lifecycle, `client.state`, Pacing & Product UX (`R-SESS`, `R-STATE`, `R-TIME`, `R-PROD`)

### 5.1 Session Handshake & Three-Stop Semantics (`R-SESS-01..13`)

- **Capabilities**: `frame.inspect`, `frame.inspect.region`, `vision.tile_grid`, `live`, `voice.out`, `ui.surface.v1`, `ui.pinned.v1`, plus eligible `seed.direct`, `input.local_confirm`, `input.open_app`, `app.quit`, `draw`, `ink.norm1000`. `seed.direct` follows one rule on both clients (`provider != "raixis" || qwen_realtime`). **`seed.jev` is strictly macOS / experimental explicit opt-in only**: macOS advertises `"seed.jev"` only when Seed-Realtime is active and the user explicitly opted in via a build-time test gateway bundle (`StarDiveTestGateway` `Info.plist` flag + Jev preference) or an explicitly saved TypeSafe Jev API key (`TYPESAFE_API_KEY` / `BrainLaunch.jevKey`) in open-source non-Raixis builds; **Windows Desktop keeps `advertise_jev = false` by default** (`session_host.rs` never enables it) and never advertises `"seed.jev"` unsolicited (only an explicit `ClientConfig.advertise_jev = true` alongside `advertise_live && advertise_seed_direct && owner_token && Drive` can emit it). **`app.quit` is strictly opt-in for interactive desktop owner sessions** (`allowsAppQuit` on macOS, `allows_app_quit` on Windows, both defaulting to `false`, requiring a non-blank `owner_token`, and disabled in CLI/headless/demo/first-look/quiet/self-test sessions).
- **Unified Session Across Text & Voice (`R-SESS-13`)**: Text and Live voice reuse one WebSocket session.
- **Three Decoupled Stop Controls (`R-SESS-07`, `R-PROD-11`, `R-PROD-14`)**: Mic Toggle (`LeftShift+Z` → `live.stop{keep_task: true}`), Stop Task (`LeftShift+X` / red `■` → task stop without altering mic), Emergency Stop (Double-Esc within `1.0 s` → stops both).

### 5.2 `client.state` & Frame Pacing (`R-STATE-01..08`, `R-TIME-01..11`)

- **`client.state` Fields**: `{held, frontmost_app, frontmost_bundle, pointer, ax_focus, frames_held, frames_held_since}`. On the shared single screen, `frontmost_bundle` carries the macOS bundle ID on macOS and executable name / UWP AUMID on Windows; `ax_focus` carries `{role, title, context?, after_cmd?}` (never `dialog` or `value`); `frames_held` is omitted when clear.
- **Frame Pacing & Backpressure**: `250 ms` cruise / `60 ms` post-action verification (`3.5 s` window) / `150 ms` quiet confirmation; bounded `16`-video / `64`-audio queues never blocking control messages or orphaning `media.frame.meta`.
- **StarDive Aligned Cruise Sizing & Inspect Compatibility (`R-TIME-11` / `CAP-VISION-01`)**: While StarDive Qwen fast-brain mode (`qwen-direct` / `raixis-realtime:qwen3.8-omni-flash-realtime`) is active with `seed.direct` (`stardiveSampling` on macOS; foreground `Mode::Drive` on Windows), no per-request `frame.inspect` `maxEdge` is set, and (on Windows) no explicit `STARDIVE_MAX_EDGE` environment override is set, both macOS (`Mapping.alignedFrameSize`) and Windows (`aligned_cruise_size`) emit cruise frames at the exact `32×32`-aligned `768`-token grid (`MIN_LIFT_RATIO = 0.41`, banker's ties-to-even rounding, e.g. `1152×640` on 16:9 4K/2K/1080p) verified across Python, Swift, and Rust by [`tests/fixtures/tile_grid_parity.json`](../../tests/fixtures/tile_grid_parity.json) so Brain's `passthrough_jpeg` forwards frames with zero JPEG decode/resize/re-encode. On-demand full-screen `frame.inspect` (`max_edge` clamped to `1280..=4096`) uses nearest-integer proportional rounding (`Mapping.frameSize` / `fitted_size_rounded`) so Brain's `same_tiled_surface` and Gate 3 `matches_capture_sizes` (comparing pre-fit native `256×160` grids across scales on Windows) recognize cruise ↔ inspect pairs across all monitor resolutions without false `stale_target` vetoes. Non-StarDive planner sessions, Windows `Mode::Background`, idle UI turns, and Windows `STARDIVE_MAX_EDGE` overrides preserve proportional sizing (`CaptureOptions.maxEdge` on macOS; `adaptive_max_edge` / `STARDIVE_MAX_EDGE` on Windows).

### 5.3 Product UX Invariants (`R-PROD-01..20`, `R-QUIT-01`)

- **Dialogue Confirmation UX (`R-PROD-12`)**: Read-only Corner Answer + black Agent Island dialogue confirmation across both voice and typed replies (typing tasks, Qwen mode, MCP peer approval, and muted-mic sessions open the Island text box for explicit phrase confirmation); zero clickable Approve/Cancel buttons or countdown timers, and both `approveSettle` (500 ms) and injected-input checks remain enforced.
- **Confirmed Silent Self-Quit (`R-QUIT-01` / `CAP-QUIT-01`)**: Verified across Python, Swift, and Rust by [`self_quit_cases.json`](../../protocol/client-contract/self_quit_cases.json). When the user asks StarDive to quit itself (`quit_self`), the shared Brain MUST always interrupt in-flight tasks/confirmations (including deterministic entry-time and post-stream final-ASR `is_self_quit_intent` interception in Live `native_vad` voice mode so unambiguous requests never silently turn into bare `done`), reset the local VAD onset gate (`reset_gate()` / `reset_candidate()`), and ask once in Corner Answer via Dialogue Consent (`kind="question"`, zero buttons, zero countdown, `120 s` TTL) for explicit spoken or typed confirmation (supporting audio-only confirmation during `frames_held` with zero screen frame upload, anchored on `Session._pending_self_quit_at` across voice↔text transitions, and skipping goal/dialogue/long-term-memory pollution). Live open-mic confirmations enforce a `600 ms` post-prompt settle guard against trailing audio, wait up to `450 ms` for late `input_audio_transcription.completed` while filtering stale prior-turn `item_id` transcripts, and when transcription is enabled require final-ASR approval verification on `confirm_allow` (rejecting empty/noise/filler/partial/casual/unrelated speech); noise bare `done`/`answer`/empty outputs or transient voice barge-in cancellations preserve unexpired pending confirmation (without extending the `120 s` TTL) via bidirectional `_effective_pending_confirm()` reconciliation, whereas explicit stop, `cancel_tools`, `user_takeover`, `memory_revoked`, `scope_changed`, expiry, or `Session._clear_pending_self_quit()` clear it fail-closed. Upon confirmation, Brain emits `app.quit` (`{"reason": "user_request"}`) ONLY when `owner is True`, non-blank `owner_proof`, connected non-local non-stopping session, and `"app.quit"` advertised (`src/freefall/server/app_quit.py`). Both macOS (`ClientSession.swift` + `AppState.swift`) and Windows (`clients/core/src/session.rs` + `clients/windows-app/src-tauri/src/{session_host,main,answer}.rs` + `clients/windows-app/ui/app.js`) fail closed unless `allowsAppQuit`/`allows_app_quit`, verified HMAC `owner_proof`, non-blank `owner_token`, not stopped/closed, not `screens_asleep`, not in active takeover, not duplicate in-flight, and valid `reason` (`None | "user_request"`), and never in demo/first-look/quiet/self-test/without-capture modes; upon accept, both flush downlink voice/stop speech, release held input silently without emitting `computer.input.nack` or stop-error notices, clear/hide Corner Answer, and terminate the application immediately and silently (zero toast, zero delay).
- **Unified History & Global Memory (`R-PROD-06..08`)**: Single global per-user companion memory (`~/.stardive/memory.json` on macOS; DPAPI `~/.stardive/memory.bin` on Windows), disabling pauses read/write without erasing, explicit clear button purges; task history records both completed and failed steps while keeping non-terminal step failures silent on the Island/Corner Answer.
- **Non-Blocking Settings & Draggable Island (`R-PROD-05`, `R-PROD-19`)**: Settings remain editable during Live standby (changing token limit defers restart cleanly without killing active Live listening and never overrides untouched `config.toml`). Floating Island drag reposition (`centerX + topInset` per stable display ID, live clamp, `8 pt` snap-back, double-click/menu reset, disabled during typing) is tracked symmetrically in `parity_matrix.json`.
- **No Unilateral Animated Custom Pointer/Cursor Action VFX (`R-PROD-20`)**: Neither macOS nor Windows may unilaterally enable animated action-execution custom pointer/cursor VFX (glass cursor, synthetic wake/trail, click ripple); both clients keep animated custom pointer VFX disabled in island mode unless symmetrically designed, contracted, and enabled on both platforms. Existing static safety-preview and `point` annotation indicators (such as macOS `LandingPointer` / `$state.showBuddy`) and screen drawing annotations (`#drawingOn`) remain explicitly preserved.

---

## 6. Host↔Brain Security & System Lifecycle Contracts (`R-SEC`, `R-LIFE`)

These boundaries were previously uncontracted and are now mandatory across both macOS and Windows:

1. **Stdin Secret Delivery & Redaction (`R-SEC-04`)**: Desktop launchers pass API keys, `owner_token`, and session credentials over a single-line JSON stdin pipe (`FREEFALL_SECRETS_STDIN=1`, `{schema: 1, owner_token, keys, ...}`), scrubbing `FREEFALL_*` secrets from child environment variables. `src/freefall/redact.py` must scrub exact values from **both** `os.environ` and `secrets_store`, and token refreshes in `stardive serve` must persist rotated refresh tokens cleanly with cross-process locking.
2. **External Control Channel Default-Off & Fail-Closed Peer Approval (`R-SEC-03`)**: Managed owner-only brains disable external control sockets by default (`external_control=False`). Both macOS and Windows desktop Settings expose an explicit opt-in switch (`Privacy & Safety → Safety → External tools (MCP)`) that starts/restarts the managed brain with `--external-control` (default OFF). When explicitly enabled, foreign local processes require one-time dialogue approval on **both** macOS/Linux (`AF_UNIX` peer PID) and Windows (loopback TCP peer PID); unresolved peer identities must always fail closed (`return None, ""`, never `os.getpid()` and never wildcard-cached).
3. **Boot-Time Hotfix Verification & Official Endpoint Locking (`R-SEC-05`)**: `scripts/brain_boot.py` verifies Ed25519 signatures and full extracted-tree SHA-256 hashes before loading any hotfix overlay, and official builds lock Raixis endpoints symmetrically across CLI and desktop launchers.
4. **Endpoint Integrity Protection (`R-SEC-02`)**: Persisted custom API/brain endpoint URLs must be protected against silent local tampering (Keychain HMAC-SHA256 on macOS; DPAPI/HMAC seal on Windows) and fail closed to safe defaults on integrity mismatch or when the OS integrity key store (e.g. macOS Keychain) is unavailable at launch (preserving persisted user settings untouched while failing closed in memory).
5. **Sleep / Display-Off / Screen-Lock Lifecycle (`R-LIFE-01`)**: On OS sleep, display power-off, screen lock, or user switch, both macOS and Windows desktop clients immediately pause Live voice, cancel active tasks (`input.nack`), decline pending confirmations, and reject any late arriving commands with canonical zero-delivery `screen_unavailable`.

---

## 7. Shared Fixtures, Bidirectional Parity Matrix & PR Guard

All executable contract artifacts live in [`protocol/client-contract/`](../../protocol/client-contract/README.md) and are enforced by:

- **Python**: [`tests/test_client_contract.py`](../../tests/test_client_contract.py) (`pending_python.json`, `platform_forks_allowlist.json`)
- **Swift**: [`app/Tests/FreefallCoreTests/ClientContractTests.swift`](../../app/Tests/FreefallCoreTests/ClientContractTests.swift) + [`app/Tests/FreefallClientTests/ClientContractClientTests.swift`](../../app/Tests/FreefallClientTests/ClientContractClientTests.swift) (`pending_swift.json`)
- **Rust**: [`clients/core/tests/client_contract.rs`](../../clients/core/tests/client_contract.rs) (`pending_rust.json`)

All current cross-platform gaps and Phase 2 burn-down items are tracked directly in [`parity_matrix.json`](../../protocol/client-contract/parity_matrix.json), [`open_resolution.json`](../../protocol/client-contract/open_resolution.json), and `pending_{python,swift,rust}.json` rather than prose lists so CI fails the moment any entry drifts or becomes stale.
