# StarDive Brain↔Client Contract Specification

> Baseline: `origin/main` @ `ace6ea4a` integrated with `#843` (Rust core & Windows engine), `#844` (Windows shell), and `#842` (shared Python brain).
> Wire schema: [`protocol/freefall-protocol.v1.json`](../../protocol/freefall-protocol.v1.json) (v1).
> Executable fixtures: [`protocol/client-contract/`](../../protocol/client-contract/README.md).

---

## 1. Architectural Invariants & Golden Rules

### 1.1 Dual Native Clients, One Contract

StarDive maintains two native desktop clients against one shared Python brain:

- **macOS Client (Swift)**: `app/Sources/FreefallCore` + `FreefallClient` + `FreefallApp`.
- **Windows Client (Rust)**: `clients/core` + `clients/windows` + `clients/windows-app` (with `clients/core` shared across Windows and Linux).
- **Shared Brain (Python)**: `src/freefall/` (`server/`, `live/`, `brain/`, `act/`).

Source files are **not** ported line-by-line across Swift and Rust. Parity is defined and enforced across three boundaries:

1. **Single Brain Policy, Data-Driven OS Adaptations**: Prompts, planning, retry/recovery, safety decisions, stopping policy, task budgets, and user-facing copy live once in the shared Python brain. Feature routing branches on negotiated `session.create.capabilities` (for example, `direct_live_client` is unified on capability `"seed.direct"` rather than `platform != "windows"`), while data-driven OS adaptations—keyboard modifier conventions (`cmd` vs `ctrl`), Windows Drive `type` line-length chunking, OS-specific permission guidance strings, and `input.open_app` foreground settle checks—are keyed on `session.platform` and capabilities, never on the brain's host `sys.platform`.
2. **Wire & Safety Contract**: Command DSL, execution receipts (`computer.command.results` XOR `computer.input.nack`), canonical error codes, zero-delivery semantics, safety gate rules, and key normalization obey one contract validated by shared JSON fixtures in `protocol/client-contract/`.
3. **Product UX Invariants**: Agent Island, Corner Answer, verbal confirmation handoff, and decoupled Mute vs Stop vs double-Esc behave identically on both platforms.

### 1.2 Fact-Only Client Principle

- **Clients execute and report facts**: A native client validates local safety gates, dispatches OS/accessibility actions, and reports objective facts in `observed` (channel `via`, posted event count `posted`, coordinates, readback status).
- **Policy belongs to the brain**:
  - **Retries & task termination**: Clients must not abort tasks over heuristic policy checks (e.g., disabled button state in foreground Drive, multi-window `open` ambiguity, slow app foregrounding, or 1 px cursor jitter).
  - **Single token budget**: Long-running task termination is governed solely by the brain's configurable per-task token budget (default `250,000`; options `250k / 500k / 1M / unlimited`, plus objective stall circuit-breakers). Clients enforce **zero** task-level wall-clock timeouts (only transport-level connect and `live.start` ack timeouts).
  - **Terminal-only frontend feedback**: Clients never invent or rewrite user-facing error prose via substring matching. User-facing Corner Answer alerts appear **if and only if** the task stopped because of the error; non-terminal step errors or automatic retries stay silent on the Island/Corner Answer and are recorded only in logs, task history, and diagnostics.

### 1.3 Single-Screen-Only Isolation (`#801`–`#806`)

- **At most one shared display**: `session.create.displays` contains at most 1 selected display (`maxItems: 1`). Linked multi-display mosaics (`display_segments`, `live.shared-displays`, `screen.segments.v1`, read-only reference displays) do not exist.
- **No single-app / single-window capture**: `capture="app"`, `target_app`, `ax.elements`, `input.single_window`, `input.private_click`, and `input.bound_type` are permanently removed and rejected by `freefall-protocol.v1.json`.
- **Two execution modes only**: `drive` (foreground physical input with takeover arbitration, default) and `background` (non-intrusive background dispatch).
- **Strict cross-display isolation**: Unshared displays are completely invisible to the brain. When the cursor leaves the shared display, `client.state.pointer` is `null` or omitted; when the frontmost window sits on an unshared display, `frontmost_app`, `frontmost_bundle`, and `ax_focus` are `null` or omitted, and pointer dispatch outside the shared display bounds is refused before posting.

---

## 2. Wire Command & Receipt Contract (`R-RCPT`, `R-ERR`)

### 2.1 Single Terminal Receipt (`R-RCPT-01`, `R-SESS-08`)

Every command `cmd_id` in `computer.commands` has **at most one** terminal wire outcome:

- Either one `CommandResult` entry in `computer.command.results`, **XOR**
- Listing `cmd_id` in `computer.input.nack.cmd_ids` (`scope ∈ {"user-input", "escape", "permission"}`).

A client **must never** emit both `computer.input.nack` and a `CommandResult` (such as `bad_command: interrupted by the user`) for the same `cmd_id`. Duplicate `cmd_id`s are ignored without re-execution or duplicate receipts. Brain-initiated `cancel_actions` drops unstarted queued commands silently without emitting NACK or `bad_command`.

### 2.2 Delivery Fact Model & `observed` (`R-RCPT-02..09`)

1. **Mandatory `observed.via`**: Every `CommandResult` (`ok: true` and `ok: false`) must include `observed.via` from the canonical channel set:
   `none`, `noop`, `overlay`, `hid-events`, `pid-events`, `ax-press`, `ax-focus`, `ax-insert`, `ax-value`, `ax-confirm`, `ax-select-all`, `ax-read`, `workspace`, `clipboard`.
2. **Zero Delivery (`not_executed`, `R-RCPT-02..03`)**:
   - For non-confirm refusals where **zero** OS or accessibility events were dispatched, zero delivery (`not_executed`) is proven by `observed.via == "none"` with `observed.posted` either `"0"` or omitted (never non-zero). The macOS client emits `{"via": "none"}` on non-confirm zero-delivery failures while the Rust client emits `{"via": "none", "posted": "0"}`; Python `WireSink` treats both identically as `not_executed = True`.
   - **`local_ax_guard_confirm` exception (`R-RCPT-09`)**: A Gate 4 confirmation handoff receipt **must** include explicit `"posted": "0"` alongside `confirm_token` and `confirm_summary`:
     ```json
     {
       "cmd_id": "c_0001",
       "ok": false,
       "at": 12.34,
       "error": "local_ax_guard_confirm",
       "observed": {
         "via": "none",
         "posted": "0",
         "confirm_token": "cfm_0123456789abcdef",
         "confirm_summary": "Delete item"
       }
     }
     ```
     A `local_ax_guard_confirm` receipt omitting `"posted": "0"` is never trusted as unexecuted.
   - Proving zero delivery allows the brain fast-lane (`qwen_direct`) and `WireSink` to replan on fresh frames (`stale_target` / `stale_context`) without locking the command into the mutating replay lock (`effect_unknown`).
3. **Partial Delivery (`R-RCPT-04..05`)**: When $\ge 1$ OS/AX events were posted before failure or target loss, `ok: false` reports the actual channel in `observed.via`, the count of posted events in `observed.posted` (`"<N>"` or `"unknown"`), and `at` equal to the session clock instant right before the first posted OS event (or mouse-up instant for `drag`).
4. **Collateral Queue Flush (`R-RCPT-08`)**: When a direct-review action fails, returns `effect_unknown`, or a close/quit chord fails, remaining queued commands in the batch are aborted without dispatch and reported individually as `stale_target` with zero-delivery `observed` (`via: "none"`, with `posted` omitted or `"0"`).
5. **Privacy & Fact Hygiene (`R-RCPT-06`)**: `observed` contains only structural facts (strings, plus `text_caret` where permitted by schema). Raw control text values (`value`) and localized human sentences never cross the wire in `observed` or `error`.

### 2.3 Canonical Error Code Catalog (`R-ERR-01..13`)

Wire `error` strings follow `<code>` or `<code>: <ascii_detail>`, where `<code>` is a stable `snake_case` identifier listed in [`error_codes.json`](../../protocol/client-contract/error_codes.json). The brain branches solely on `<code>` (`seed_trace.error_code`).

| Category | Canonical Code(s) | Delivery | Contract Rule |
|---|---|---|---|
| Gate 1 temporal / epoch / cooldown | `stale_context` | Zero | `effective_ts < last_interrupt_ts`, `epoch < min_accepted_epoch`, invalid timestamp/epoch, physical takeover cooldown (`0.45 s`), or cancelled `wait`. |
| Gate 2 read-only & mode | `readonly_mode`, `read_only_display`, `mode_unavailable` | Zero | `readonly_mode` blocks mutating + `move`/`release`. Stopped session or `cmd.mode != session.mode` returns `mode_unavailable` (never `bad_command`). |
| Gate 3 & frame / target freshness | `stale_target` | Zero (usual) | Local `64×64` ROI mutated, `1500 ms` frame age mutated, explicit `frame_seq` evicted from ring, display/surface changed, `confirm_token` mismatch/expiry, or `secure_input_active`. |
| Gate 4 confirmation handoff | `local_ax_guard_confirm`, `local_ax_guard_cancelled`, `local_ax_guard_timeout` | Zero (`posted: "0"`) | `local_ax_guard_confirm` includes explicit `"posted": "0"`, single-use `confirm_token`, and `confirm_summary`. Token never persisted to disk logs. |
| Frame mapping | `no_frame_mapping` | Zero | Coordinate or element command lacks any frame mapping. **Pure keyboard commands (`press`, `type`, `hold`, `release`) do not require `frame_seq`**; an explicit evicted `frame_seq` returns `stale_target`. |
| Scope & target binding | `off_target_window`, `off_target_app`, `off_target_element`, `no_target_app`, `target_not_front`, `target_changed`, `opened_app_not_at_target`, `background_focus` | Zero (`target_changed` partial when mid-type) | Shared display boundary, Background target binding, or element ownership checks. Foreground Drive pixel clicks never fail for child-HWND hover shifts or `0 px` landing checks. |
| AX / element verification | `element_disabled`, `ax_focus_failed`, `focus_unverified`, `selection_unverified`, `replacement_unverified`, `insertion_unverified`, `press_unverified` | Zero or Partial | **`element_disabled` applies only to AX/UIA action paths** (element commands, Background AX click/insert). Foreground Drive pixel clicks post HID normally (`R-ERR-05..06`). |
| Close / quit uncertainty | `effect_unknown` | Partial | Close/quit chord posted, but process/window exit could not be confirmed (`observed.quit = "unverified"` on close/quit chords only). |
| App / URL / folder launch | `open_not_found`, `open_needs_location`, `open_invalid_url`, `open_scheme_refused`, `open_unavailable`, `ambiguous_app`, `unsupported_app`, `open_failed`, `open_timeout` | Zero (`open_timeout` unknown/partial) | Lookup, capability (`open_unavailable`), or OS launch failures only. Once launch/activation is issued, client returns `ok: true` with `observed` facts (`open`, `opened_app`, `front`); multi-window or slow foregrounding is not a client error (`R-ERR-08`). |
| OS permission / UIPI / physical modifier | `post_permission_denied`, `event_creation_failed`, `user_modifier_held` | Zero or Partial | Accessibility permission missing, UIPI/secure-desktop block, or user physically holding a non-exempt modifier key in Drive (`user_modifier_held`). Reported per step without killing the session (`R-ERR-10`, `R-TAKE-07`). |
| Clipboard & overlay | `copy_failed`, `draw_paused`, `draw_secure_field`, `draw_limit` | Zero | `copy X Y W H` writes brain-cut `cmd.image.png` directly to the OS clipboard without requiring an overlay (falling back to retained local frame crop only when `image` is absent) and reports `copy_failed` with zero-delivery `observed` on failure (`R-ERR-11`). |
| Grammar & safety chord refusal | `bad_command` | Zero | Malformed DSL line, out-of-bounds frame coordinates, OS-critical session chords, typing while agent shortcut modifier is held, or split close chords. |

---

## 3. Command DSL, Key Normalization & Event Planning (`R-CMD`, `R-PLAN`)

### 3.1 Canonical Line Grammar (`R-CMD-01..06`, `R-CMD-13..21`)

- **Verbs**: `move`, `click`, `double`, `drag`, `scroll`, `type`, `press`, `hold`, `release`, `wait`, `open`, `copy`, `inspect`, `point`, `say`, `done`, `note`, `task`, `focus`, plus overlay drawing verbs (`box`, `highlight`, `circle`, `ellipse`, `line`, `arrow`, `stroke`, `step`, `label`, `card`, `text`, `pen`, `marker`, `erase`, `clear`, `answer`, optional `ink ` prefix).
- **Numbers & Bounds**: Decimal numbers within `Int32` rounded half-to-even (`round_ties_even`). Frame-pixel coordinates outside `[0, width) × [0, height)` are rejected with zero delivery (`bad_command`).
- **Strings & `copy` (`R-CMD-06`, `R-CMD-19`)**: Quoted escapes `\n`, `\t`, `\"`, `\'`, `\\` (unknown escapes preserved verbatim); `type` length `1..=2000` characters (`MAX_TYPE_CHARS = 2000`); `open` length `1..=200` printable characters; `wait` `0..=10000` ms (`MAX_WAIT_MS = 10000`). `copy X Y W H` (`W, H >= 8`) consumes the brain-cut `cmd.image.png` directly (falling back to a retained shared-frame crop only when `image` is omitted), posts zero OS input, and returns `observed: {"via": "clipboard", "copied": "picture"}` or zero-delivery `copy_failed`.

### 3.2 Key Normalization & Chords (`R-CMD-07..12`, `R-CMD-16..18`)

Shared test cases live in [`keys_cases.json`](../../protocol/client-contract/keys_cases.json).

1. **Delete vs ForwardDelete Invariant (`R-CMD-09`)**:
   - `delete`, `backspace`, and `bksp` normalize to `"delete"` (**Backspace**: macOS virtual keycode `51`, Windows `VK_BACK 0x08`).
   - `forwarddelete` and `del` normalize to `"forwarddelete"` (**Forward Delete**: macOS virtual keycode `117`, Windows `VK_DELETE 0x2E`).
   - Wire key normalization is governed by the target session contract, not by the brain's host `sys.platform`.
2. **Canonical Modifiers & Aliases (`R-CMD-08..11`)**:
   - `command`, `meta`, `super`, `win`, `⌘` → `"cmd"` (literal ⌘ on macOS, literal Win key on Windows; clients never swap `cmd` ↔ `control`).
   - `ctrl`, `ctl`, `⌃` → `"control"`; `alt`, `opt`, `⌥` → `"option"`; `⇧` → `"shift"`.
   - `enter`, `ret`, `↩` → `"return"`; `esc` → `"escape"`; `pgup`/`page_up` → `"pageup"`; `pgdn`/`page_down` → `"pagedown"`; `arrowleft`/`arrowright`/`arrowup`/`arrowdown` → `"left"`/`"right"`/`"up"`/`"down"`; `spacebar` → `"space"`; `plus` → `"+"`.
   - `press`, `hold`, and `release` normalize key names and reject unknown keys before event dispatch.
   - Trailing `++` in a combo (e.g. `cmd++`, `control++`) denotes modifier + `"+"`; a standalone `+`, leading `+t`, trailing `cmd+`, or middle `a++b` is rejected.
3. **Close & Session Chords (`R-CMD-16..18`)**:
   - Close chords: `cmd+w` (window) / `cmd+q` (quit) on macOS; `ctrl+w`, `ctrl+f4` (window) / `alt+f4` (quit) on Windows. Splitting a close chord across `hold` + `press` is rejected (`bad_command: use a single close chord`).
   - OS-critical session chords (macOS Lock Screen / Log Out / Force Quit; Windows `Ctrl+Alt+Del`, `Win+L`, `Ctrl+Shift+Esc`) are unconditionally refused by the client.
   - Typing (`type`) while the agent holds `cmd` or `control` (plus `option`/`Alt` on Windows where Alt triggers menu accelerators) is refused.

### 3.3 Event Planning & `platform_params.json` (`R-PLAN-01..11`)

OS-neutral event planning rules are identical across clients; approved OS-level timing adaptations are declared in [`platform_params.json`](../../protocol/client-contract/platform_params.json):

- **Pixel Mapping (`R-PLAN-09`)**: Frame pixel `(px, py)` maps to pixel center `(region.x + (px + 0.5) * sx, region.y + (py + 0.5) * sy)`.
- **Click & Double (`R-PLAN-01..02`)**: `mouse_move(x, y)`, followed by `(mouse_down, mouse_up) × count`.
- **Drag (`R-PLAN-03`)**: `mouse_move(start)`, `mouse_down(left)`, `sleep(50 ms drive / 17 ms background)`, **8 linear interpolation steps** to `end` each followed by `sleep(12 ms drive / 8 ms background)`, then `mouse_up(left)` at `end`.
- **Press Ordering (`R-PLAN-04`)**: Modifiers in the combo press down first (in written order), main keys press down and release, then modifiers release in reverse order (`press t+cmd` → `cmd↓ t↓ t↑ cmd↑`).
- **Scroll (`R-PLAN-08`)**: `40` screenshot pixels per wheel line (`120 px` = `3` lines per notch). Wheel lines $= -\text{round\_half\_even}(\text{px} / 40)$, clamping non-zero sub-line distances (`1..=20 px`) to $\pm 1$ (positive wheel lines scroll up/left).
- **Idempotent Hold & Release (`R-PLAN-10..11`)**: Repeating `hold` on an already-held key/button or `release` on an unheld key/button emits zero duplicate events. `release all` releases held mouse button first, then held keys in reverse press order; emergency stop (`let_go`) moves a held mouse button back to its press-down point before releasing so partial drags never click an unintended drop target.

---

## 4. Safety Gates, Secure-Field Hold & Takeover (`R-G1..G4`, `R-HOLD`, `R-TAKE`)

### 4.1 Five-Gate `FinalReviewGate` (`R-G1`, `R-G2`, `R-G3`, `R-G4`)

Every action passes five sequential pure-memory gates right before OS dispatch (shared test cases in [`gate1_cases.json`](../../protocol/client-contract/gate1_cases.json)):

1. **Gate 1 — Temporal, Epoch & Cooldown Fence (`R-G1-01..07`)**:
   - `effective_ts = min(frame_ts, captured_ts)` when both are non-negative (`captured_ts` alone applies whenever `last_interrupt_ts > 0`). Non-finite or negative `frame_ts` fails closed (`stale_context: invalid_frame_ts`).
   - If `effective_ts < last_interrupt_ts` → `stale_context` (`frame_ts_before_interrupt`).
   - If `epoch < min_accepted_epoch` → `stale_context` (`epoch_superseded`). Valid higher epochs monotonically raise `min_accepted_epoch`.
   - `advanceEpochFloor()` advances `min_accepted_epoch = (highest_observed_epoch ?? 0) + 1` once `input.nack` is transmitted, without double-counting `interrupts_recorded`.
   - `resetEpochForNewLiveRun()` resets `min_accepted_epoch = 0` and `highest_observed_epoch = nil` when a new Live provider session is confirmed, while preserving monotonic `last_interrupt_ts`.
   - **Physical Takeover Cooldown (`0.45 s`)**: After a physical user takeover (`physicalTakeover: true`), mutating actions with `now_ts - last_physical_takeover_ts < 0.45` are vetoed with `stale_context` (`takeover_cooldown`) **after** validating and recording their `epoch`; continued user physical activity extends `last_physical_takeover_ts`; read-only / non-mutating actions pass.
   - Screen annotations (`ink.draw` / `draw`) also evaluate Gate 1 before rendering.
   - Gate 1 is re-checked (`recordEpoch: false`) after Gate 4 AX reads and before posting OS events.
2. **Gate 2 — Read-Only, Mode & Own-UI Boundary (`R-G2-01..07`)**:
   - `readonly_mode` vetoes mutating commands, `move`, and `release` (`readonly_mode`).
   - Target display must match the single shared display; StarDive's own process/windows are never clicked or typed into.
3. **Gate 3 — Local ROI & Frame Freshness (`R-G3-01..10`)**:
   - Direct-review pointer commands (`click`, `double`, `drag` start & drop, `scroll`, `move`) verify the local `64×64` patch (`radius = 32`) on a `256×160` 3-plane RGB grid across intermediate frames and post-hover (`afterMove`) before mouse-down, tolerating a 1-column $\le 5$-cell vertical caret blink while rejecting single-cell status-dot flips and multi-cell popups (`stale_target`).
   - All coordinate commands (`inspect` excluded) older than `1500 ms` (`FrameHistory.staleMs = 1500`, `radius = 48`) whose target region changed—or whose explicit `frame_seq` was evicted from the ring ($\ge 64$ frames)—fail closed with `stale_target`.
4. **Gate 4 — High-Risk Semantic Review & `confirm_handoff` (`R-G4-01..19`)**:
   - Evaluates native AX/UIA control metadata (`role`, `title`, `label`, `value`, `dialog`, `default_button`) within budget ($\le 50\text{ ms}$ normal, $\le 200\text{ ms}$ sensitive/post-approval) against the high-risk lexicon (payment, trading, deletion, account/power), safe compound exclusions, destructive delete chords, unconditional `Cmd/Ctrl+Return`, and Return/Space focus submission.
   - AX timeout/unavailability fails closed (`local_ax_guard_timeout` / `local_ax_guard_cancelled`) when `sensitive_intent == true` or a high-risk dialog was seen within `0.75 s`.
   - **Handoff Lifecycle**: When `confirm_handoff == true` and no `confirm_token` is attached (in both official and open-source self-compiled builds, independent of `owner_token`), a high-risk match mints a single-use `cfm_<hex>` token (`TTL <= 300 s`) and returns `local_ax_guard_confirm` with `observed: {"via": "none", "posted": "0", "confirm_token": ..., "confirm_summary": ...}`.
   - **Token Retry**: The brain strips/omits `confirm_handoff` when resubmitting with `confirm_token`, and clients must accept the retry whether `confirm_handoff` is omitted or echoed—consuming the single-use challenge once and **never** re-entering `local_ax_guard_confirm` to mint a second token or re-prompt. Validation requires `<= 300 s`, identical mode & shared display, matching command (pointer: same verb and start/drop within `<= 2.5 px`; keyboard: identical line), unchanged recipient process identity, matching AX snapshot (or no newly exposed risk if originally unresolved), and zero physical takeover since token issuance. Mismatches return `stale_target` with zero delivery.
5. **Gate 5 — `wait` Elapsed Credit (`FinalReviewGate.deductWaitCredit`)**:
   - Deducts `round(elapsed_credit_ms)` from `wait_ms`, clamped to `[0, wait_ms]`.

### 4.2 Secure-Field Frame Hold (`R-HOLD-01..09`)

- **0 ms Pixel Hold**: Any captured frame where a password/secure text field is focused or uncertain (AX/UIA probe failure/timeout while a foreground window exists) is **withheld immediately at 0 ms**—its pixels never leave the client.
- **2.0 s Report Debounce**: `client.state.frames_held` (and `frames_held_since`) is published to the brain only after continuous frame hold reaches **`2.0 s`**, and pending `confirm_token`s are preserved during sub-2s transient holds. Once clear, frame transmission and `frames_held: null` resume immediately.

### 4.3 Physical Takeover & `InputArbiter` (`R-TAKE-01..23`)

Shared test cases live in [`arbiter_cases.json`](../../protocol/client-contract/arbiter_cases.json).

- **Self-Event & Noise Filtering**: Events carrying `StarDive.eventTag` (`0x05C7_D1FE`) and untagged `flagsChanged` events that do not change modifier state are ignored (`ignore`).
- **Double-Esc Kill Switch (`R-TAKE-04`)**: Two `Escape` key-downs within `1.0 s` (`0 <= dt <= 1.0`) return `killAll` regardless of mode or `agentBusy`, emitting `computer.input.nack{scope: "escape"}`, releasing held inputs, clearing annotations, and resetting the double-Esc pair state.
- **Busy Takeover (`R-TAKE-01..03`)**: In Drive mode while the agent is busy (planning, speaking a Live voice response, executing commands, or holding keys/buttons), user `keyDown` (including single Esc), `mouseDown`, `scroll`, `mouseDrag`, or real modifier state change returns `interrupt` (`computer.input.nack{scope: "user-input"}`).
- **Pointer Tolerance (`R-TAKE-03`)**:
  - `sensitive`: `2` motion events within `0.25 s`, any distance.
  - `standard` (default, and mandatory in `background`): `3` motion events within `0.25 s`, any distance.
  - `assistive`: `3` motion events within `0.50 s` covering straight-line Euclidean distance $\ge 48\text{ pt}$ from oldest to newest event in the `0.50 s` window (unpositioned motion events still use the `0.50 s` window).
- **Exempt Shortcuts & Platform Resilience (`R-TAKE-06..12`)**:
  - Default exempt shortcuts (`LeftShift+Z` voice toggle, `LeftShift+X` task stop) pause command dispatch while their prefix modifier is physically held (`0.35 s` hold window / `0.80 s` post-trigger release wait) instead of failing commands with `bad_command`.
  - Input hook stalls/timeouts attempt automatic re-hook and never synthesize fake double-Esc events; UIPI / elevated windows / secure desktop transitions refuse single steps or hold frames without killing the session.

---

## 5. Session Lifecycle, `client.state`, Pacing & Product UX (`R-SESS`, `R-STATE`, `R-TIME`, `R-PROD`)

### 5.1 Session Handshake & Three-Stop Semantics (`R-SESS-01..13`)

- **Capabilities**: Both clients advertise `frame.inspect`, `frame.inspect.region`, `vision.tile_grid`, `live`, `voice.out`, `ui.surface.v1`, `ui.pinned.v1`, and (when eligible) `seed.direct`, `input.local_confirm`, `input.open_app`, `draw`, `ink.norm1000`. Missing optional capabilities degrade gracefully. `seed.jev` (TypeSafe Jev third-party grounding) is advertised only after the user explicitly opts in and sees the Jev disclosure; it is never implied by `seed.direct`. `seed.direct` follows one rule on both clients: advertised unless the official Raixis account routes live voice to a non-StarDive realtime model (macOS `!usesRaixis || hostedStarDive`, Windows `provider != "raixis" || qwen_realtime`). Windows additionally limits it to owner-verified Drive sessions; Background keeps server-side review.
- **Unified Session Across Text & Voice (`R-SESS-13`)**: Switching between typed tasks and Live voice reuses the same WebSocket `session` and context (`input.text.append` accepts up to `2000` chars during Live).
- **Three Decoupled Stop Controls (`R-SESS-07`, `R-PROD-11`, `R-PROD-14`)**:
  1. **Mic Toggle / Mute (`LeftShift+Z`, tap-to-toggle)**: Sends `live.stop{keep_task: true}`. Stops microphone capture only; any in-flight desktop task continues to completion.
  2. **Stop Task (`LeftShift+X` or red `■` button)**: Sends `computer.input.nack` / task stop. Halts the active desktop task and releases held input without altering microphone listening state.
  3. **Emergency Stop (Double-Esc within `1.0 s`)**: Sends `computer.input.nack{scope: "escape"}`, halting both the active task and the Live round.

### 5.2 `client.state` & Frame Pacing (`R-STATE-01..08`, `R-TIME-01..10`)

- **`client.state` Fields**: Fixed to `{held, frontmost_app, frontmost_bundle, pointer, ax_focus, frames_held, frames_held_since}`. On the shared single screen, `frontmost_app` reports the active app name; `frontmost_bundle` is populated when keyboard input routes to that app; `ax_focus` is refreshed asynchronously so post-command reads after `FOCUS_REPORT_LAG_S = 1.2 s` reflect the settled focus.
- **Frame Pacing & Media Backpressure**:
  - Cruise minimum interval `250 ms`; post-action verification minimum interval `60 ms` across a `3.5 s` verification window, with a `150 ms` quiet confirmation frame when the screen stays static after an action.
  - Verification boundary arms **only** on real posted actions (`via ∉ {"none", "noop", "overlay"}`).
  - Media transport enforces bounded `16`-video / `64`-audio capacity that never blocks control messages, never orphans `media.frame.meta` from its binary JPEG payload, and preserves tile-diff baseline integrity—whether implemented via a drop-oldest paired `(frame, meta)` queue (as in Rust `PrioritizedTransport`) or drop-incoming with paired `meta` suppression and full-frame baseline reset (`needsFullFrameBaseline`, as in macOS `BrainConnection`).

### 5.3 Product UX Invariants (`R-PROD-01..19`)

- **Verbal Confirmation UX (`R-PROD-12`)**: High-risk confirmation prompts display as read-only text in the top-right Corner Answer while the user approves or declines verbally through the black Agent Island (or cancels via Esc). There is **no** interactive confirmation card, **no** approve/reject click buttons, and **no** visible or hover-paused countdown.
- **Unified History & Global Memory (`R-PROD-06..08`)**: Brain `task.updated` events are the single source of truth across both text and Live voice tasks for:
  1. **Desktop UI task history**: `~/Library/Application Support/StarDive/history.json` on macOS and `~/.stardive/task-history.json` on Windows.
  2. **Companion recent-task & preference memory** (`MemoryPolicy.remembers`: memory enabled, non-first-run, user-initiated, `done`, not awaiting input): stored in a single global per-user store (`~/.stardive/memory.json` with `0700`/`0600` POSIX permissions on macOS; DPAPI-encrypted `~/.stardive/memory.bin` on Windows—never sharded per model provider).
  3. **Managed fast-brain cold store**: the shared Python brain's 4-table SQLite cold store (`stardive-memory.sqlite`) encrypts payloads at rest (`SDENC1`, using a Keychain-backed key on macOS and local key storage on non-macOS) and is purged via `memory.set{clear: true}`.
- **Non-Blocking Settings & Corner Answer (`R-PROD-05`, `R-PROD-13..16`)**: Settings (memory, app notes, voiceprint, billing, sign-out) remain editable while Live is standing by or running. Corner Answer tracks stream revisions so new replies with identical text still appear after dismissal, and `problem` notices never auto-collapse.

---

## 6. Shared Fixture Suite & `pending_*.json` Discipline

Executable cross-platform contract fixtures live under [`protocol/client-contract/`](../../protocol/client-contract/README.md) and are verified by three runners:

- **Python**: [`tests/test_client_contract.py`](../../tests/test_client_contract.py) (tracked by [`pending_python.json`](../../protocol/client-contract/pending_python.json))
- **Swift**: [`app/Tests/FreefallCoreTests/ClientContractTests.swift`](../../app/Tests/FreefallCoreTests/ClientContractTests.swift) (tracked by [`pending_swift.json`](../../protocol/client-contract/pending_swift.json))
- **Rust**: [`clients/core/tests/client_contract.rs`](../../clients/core/tests/client_contract.rs) (tracked by [`pending_rust.json`](../../protocol/client-contract/pending_rust.json))

Any remaining divergence on the post-`#843`/`#844`/`#842` baseline is explicitly tracked in `pending_python.json`, `pending_swift.json`, or `pending_rust.json`. Unlisted divergences fail immediately, and listed pending cases **must still differ**—as soon as a fix lands, the runner fails until the stale pending entry is removed.

---

## 7. Known Gaps & Test Coverage Boundaries (已知差距与测试覆盖边界)

### 7.1 Shared Cross-Runner JSON Fixtures vs Native Component Suites

Not every contract rule in Sections 2–5 is currently executed by a three-language shared JSON fixture. The table below states the exact boundary between cross-runner fixture enforcement and per-platform unit/integration test suites:

| Contract Area | Shared JSON Fixture (`protocol/client-contract/`) | Native Per-Platform Coverage |
|---|---|---|
| Gate 1 temporal, epoch, takeover cooldown & `wait` credit | **Enforced** — `gate1_cases.json` (`15` multi-step traces executed in Swift & Rust; schema validated in Python) | `FinalReviewGateCoreTests.swift`, `clients/core/src/final_gate.rs` |
| Physical Takeover `InputArbiter` & double-Esc `KillSwitch` | **Enforced** — `arbiter_cases.json` (`12` traces executed in Swift & Rust; schema validated in Python) | `SafetyTests.swift`, `PointerToleranceTests.swift`, `clients/core/src/safety.rs` |
| Key & Chord Normalization (`press`, `hold`, `release`) | **Enforced** — `keys_cases.json` (`30` cases across Swift, Rust, and Python `darwin` + `win32`; `12` parse-time alias/unknown-key cases in `pending_rust.json`, `2` `win32` host-`delete` cases in `pending_python.json`) | `ParserTests.swift`, `clients/core/src/lines.rs`, `clients/windows/src/keys.rs` |
| Canonical Error Code Catalog & Brain Zero-Delivery (`not_executed`) | **Enforced** — `error_codes.json` (`54` codes checked against `seed_trace.ERRORS` and `x-client-errors`; `13` `WireSink` zero-delivery receipt cases executed in Python) | `test_final_gate_p0_p1.py`, `ProtocolSpecTests.swift`, `clients/core/tests/spec.rs` |
| `Client::execute` Wire Receipt Probes | **Partial Cross-Runner** — `error_codes.json` `rust_client_probes` (`10` probes executed end-to-end against `Client<MemTransport>` in Rust; Swift `ClientContractTests` validates `WireCommand` JSON decoding on all `10` probes rather than executing `ClientSession`, which resides in `FreefallClient`) | `app/Tests/FreefallClientTests/ClientTests.swift`, `clients/core/tests/session_fake.rs` |
| Gate 3 `64×64` 3-channel RGB+luma ROI & cross-resolution inspect | *Per-platform suites only* (no shared JSON fixture yet) | `SafetyTests.swift`, `FinalReviewGateCoreTests.swift`, `clients/core/src/tile_diff.rs` |
| Gate 4 single-use `confirm_token` TOCTOU & `50 ms`/`200 ms` AX/UIA probe | *Per-platform suites only* (no shared JSON fixture yet) | `ConfirmHandoffAndSendGateTests.swift`, `LocalAXGuardTests.swift`, `clients/core/src/ax_guard.rs`, `clients/core/src/session/feature_tests.rs` |
| Secure-field `0 ms` frame hold & `2.0 s` report debounce | *Per-platform suites only* | `SecureFieldMaskTests.swift`, `SecureFieldWebFocusTests.swift`, `clients/windows/src/win/review.rs`, `clients/core/tests/session_fake.rs` |
| `FramePacer` (`250 ms` / `60 ms` / `150 ms`) & `16`-video / `64`-audio backpressure | *Per-platform suites only* | `BrainConnectionTests.swift`, `FrameGateDriftTests.swift`, `clients/core/src/pacing.rs`, `clients/core/src/backpressure.rs` |
| WebSocket exponential-backoff auto-reconnect | *Per-platform suites only* | `BrainConnectionTests.swift`, `clients/windows-app/src-tauri/src/session_host.rs` (`SessionHost::execute_live`) |
| Agent Island & Corner Answer UI flows | *Per-platform suites only* | `IslandSessionTests.swift`, `CornerOutputTests.swift` (`app/Tests/FreefallAppTests/`), `clients/windows-app/tests/*.cjs` |

### 7.2 Tracked Divergences & Architectural Boundaries

1. **Parse-Time vs Dispatch-Time Key Alias Canonicalization (`KEY-14..25` in `pending_rust.json`)**:
   - Rust `freefall-client-core::lines::parse` lowercases key tokens and validates combo structure (`+`, `cmd++`, empty segments) at parse time, but defers alias canonicalization (`backspace`/`bksp` → `delete`, `del` → `forwarddelete`, `ctrl` → `control`, `alt` → `option`, `win` → `cmd`, `esc` → `escape`, `enter` → `return`) and unknown-key rejection to `clients/windows/src/keys.rs` at dispatch time. All `12` cases remain tracked in `pending_rust.json` until `lines::parse` adopts shared parse-time key normalization.
   - Similarly, `pending_python.json` tracks `KEY-01` and `KEY-07` under `keys_cases_win32` because `src/freefall/act/keys.py` retains its `sys.platform == "win32"` `"delete" -> "forwarddelete"` branch for legacy `freefall-lines` `lines_cases.json` parity while `qwen_direct.py` normalizes by `session.platform`.
2. **Residual Data-Driven `session.platform` Adaptations in `src/freefall/`**:
   - Roughly `120` data-driven `session.platform` checks remain in `src/freefall/` for legitimate OS differences (`cmd` vs `ctrl` shortcut generation and prompt hints, `WINDOWS_DRIVE_TYPE_CHARS` chunking, macOS Accessibility vs Windows UIPI permission guidance, and `open` foreground settle checks).
   - Capability and policy forks (`direct_live_client` excluding Windows, `SessionKey.live` splitting text/voice WebSockets, per-provider `memory-{provider}.bin` sharding, and `clipboard_unavailable` / overlay-coupled `copy`) have been eliminated in `#842`–`#844`.
   - One residual platform check sits in safety predicates: `Session.direct_live_client` and `Session.dialogue_confirm_client` still fall back to `session.platform == "windows"` so a Windows client lacking `owner_proof`, or lacking `input.local_confirm` while confirmations are on, can never skip server confirmation. It only tightens checks and stays until a capability expresses "remote client requires owner proof".
   - Product gap: the Windows client never advertises `seed.jev` (no Jev opt-in or disclosure UI yet), so TypeSafe Jev grounding, including Raixis-hosted Jev, is macOS-only. This predates the parity work and is tracked rather than enabled silently.
3. **Monolithic Core Module Size Debt**:
   - Core orchestration files (`src/freefall/live/qwen_direct.py`, `src/freefall/server/session.py`, and `clients/windows-app/src-tauri/src/session_host.rs`) remain large monoliths and are scheduled for behavior-preserving modular decomposition now that the cross-platform contract fixtures lock externally observable behavior.
