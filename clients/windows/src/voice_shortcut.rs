//! OS-neutral continuous-voice shortcut parser, system-conflict blocklist,
//! low-level key matcher state machine, and pre-start pending configuration slot.
//!
//! Shared by `StarDiveDesktop.exe` (`voice_shortcut.rs`) and unit-tested across
//! all platforms.

use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Mutex, OnceLock};
use std::time::Instant;

pub const VK_BACK: u32 = 0x08;
pub const VK_TAB: u32 = 0x09;
pub const VK_RETURN: u32 = 0x0D;
pub const VK_ESCAPE: u32 = 0x1B;
pub const VK_SPACE: u32 = 0x20;
pub const VK_PRIOR: u32 = 0x21;
pub const VK_NEXT: u32 = 0x22;
pub const VK_END: u32 = 0x23;
pub const VK_HOME: u32 = 0x24;
pub const VK_LEFT: u32 = 0x25;
pub const VK_UP: u32 = 0x26;
pub const VK_RIGHT: u32 = 0x27;
pub const VK_DOWN: u32 = 0x28;
pub const VK_DELETE: u32 = 0x2E;
pub const VK_LWIN: u32 = 0x5B;
pub const VK_RWIN: u32 = 0x5C;
pub const VK_F1: u32 = 0x70;
pub const VK_F12: u32 = 0x7B;
pub const VK_LSHIFT: u32 = 0xA0;
pub const VK_RSHIFT: u32 = 0xA1;
pub const VK_LCONTROL: u32 = 0xA2;
pub const VK_RCONTROL: u32 = 0xA3;
pub const VK_LMENU: u32 = 0xA4;
pub const VK_RMENU: u32 = 0xA5;
pub const VK_OEM_1: u32 = 0xBA; // ;
pub const VK_OEM_PLUS: u32 = 0xBB; // =
pub const VK_OEM_COMMA: u32 = 0xBC; // ,
pub const VK_OEM_MINUS: u32 = 0xBD; // -
pub const VK_OEM_PERIOD: u32 = 0xBE; // .
pub const VK_OEM_2: u32 = 0xBF; // /
pub const VK_OEM_3: u32 = 0xC0; // `
pub const VK_OEM_4: u32 = 0xDB; // [
pub const VK_OEM_5: u32 = 0xDC; // \
pub const VK_OEM_6: u32 = 0xDD; // ]
pub const VK_OEM_7: u32 = 0xDE; // '

/// System, shell, virtual-desktop, and ubiquitous app shortcuts blocked from
/// global interception (kept 1:1 with `BLOCKED_WIN_SHORTCUTS` in `ui/app.js`).
pub const BLOCKED_WIN_SHORTCUTS: &[&str] = &[
    "Ctrl+C",
    "Ctrl+V",
    "Ctrl+X",
    "Ctrl+Z",
    "Ctrl+Y",
    "Ctrl+A",
    "Ctrl+S",
    "Ctrl+P",
    "Ctrl+N",
    "Ctrl+O",
    "Ctrl+F",
    "Ctrl+W",
    "Ctrl+T",
    "Ctrl+Tab",
    "Ctrl+Shift+Z",
    "Ctrl+Shift+Esc",
    "Ctrl+Alt+Delete",
    "Alt+F4",
    "Alt+Tab",
    "Win+L",
    "Win+D",
    "Win+E",
    "Win+R",
    "Win+Tab",
    "Win+V",
    "Win+Shift+S",
    "Win+Space",
    "Ctrl+Win+Left",
    "Ctrl+Win+Right",
    "Ctrl+Win+D",
    "Ctrl+Win+F4",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HookAction {
    PassThrough,
    Swallow,
    TriggerAndSwallow,
}

/// Which global shortcut slot fired (`LeftShift+Z` mute/unmute vs `LeftShift+X` stop task only).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TriggerKind {
    VoiceToggle,
    StopTask,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MultiHookAction {
    PassThrough,
    Swallow,
    TriggerAndSwallow(TriggerKind),
}

/// Grace window (ms) while holding modifiers that prefix an exempt shortcut so
/// pressing `Left Shift` before `Z`/`X` never triggers Drive takeover (1:1 with macOS 350 ms).
pub const DRIVE_EXEMPT_PREFIX_GRACE_MS: u64 = 350;
/// Post-trigger window (ms) during which releasing the exempt shortcut's modifier
/// or key never triggers Drive takeover (1:1 with macOS 800 ms release cap).
pub const DRIVE_EXEMPT_TRIGGER_CAP_MS: u64 = 800;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ShortcutBinding {
    pub vk: u32,
    pub ctrl: bool,
    pub alt: bool,
    pub win: bool,
    pub shift: bool,
    pub left_shift_only: bool,
}

impl Default for ShortcutBinding {
    fn default() -> Self {
        Self {
            vk: b'Z' as u32,
            ctrl: false,
            alt: false,
            win: false,
            shift: false,
            left_shift_only: true,
        }
    }
}

impl ShortcutBinding {
    /// Default global shortcut to stop only the running task while keeping voice listening intact.
    pub fn default_stop_task() -> Self {
        Self {
            vk: b'X' as u32,
            ctrl: false,
            alt: false,
            win: false,
            shift: false,
            left_shift_only: true,
        }
    }
    /// Parse a canonical shortcut string (e.g. `"LeftShift+Z"`, `"Ctrl+Alt+V"`, `"F8"`).
    /// Returns `Ok(None)` for empty string (disabled), or `Err` for invalid/unsafe specs.
    pub fn parse(spec: &str) -> Result<Option<Self>, String> {
        let trimmed = spec.trim();
        if trimmed.is_empty() {
            return Ok(None);
        }
        let mut ctrl = false;
        let mut alt = false;
        let mut win = false;
        let mut shift = false;
        let mut left_shift = false;
        let mut vk: Option<u32> = None;

        for raw_part in trimmed.split('+') {
            let part = raw_part.trim();
            if part.is_empty() {
                return Err("快捷键格式无效".into());
            }
            match part.to_ascii_lowercase().as_str() {
                "ctrl" | "control" => ctrl = true,
                "alt" | "option" => alt = true,
                "win" | "meta" | "super" => win = true,
                "shift" => shift = true,
                "leftshift" | "lshift" => left_shift = true,
                other => {
                    if vk.is_some() {
                        return Err("快捷键只能包含一个主键".into());
                    }
                    vk = Some(parse_key_vk(other).ok_or_else(|| format!("不支持的按键：{part}"))?);
                }
            }
        }

        let vk = vk.ok_or_else(|| "快捷键缺少主键".to_string())?;
        if vk == VK_ESCAPE {
            return Err("Esc 固定用于急停，不能设为语音快捷键".into());
        }
        let is_function_key = (VK_F1..=VK_F12).contains(&vk);
        // If combined with Ctrl/Alt/Win, LeftShift normalizes to standard Shift.
        let left_shift_only = left_shift && !shift && !ctrl && !alt && !win;
        let effective_shift = (shift || left_shift) && !left_shift_only;

        if !ctrl && !alt && !win && !left_shift_only && !is_function_key {
            return Err("请加上 Ctrl、Alt、Win 或使用左 Shift（也支持 F1–F12）".into());
        }
        if ctrl && effective_shift && !alt && !win && vk == VK_SPACE {
            return Err("与「打开指令框（Ctrl + Shift + Space）」冲突".into());
        }

        let binding = Self {
            vk,
            ctrl,
            alt,
            win,
            shift: effective_shift,
            left_shift_only,
        };
        let canonical = binding.canonical();
        if BLOCKED_WIN_SHORTCUTS.contains(&canonical.as_str()) {
            return Err(format!("{canonical} 已被系统或常用应用占用，请更换组合键"));
        }

        Ok(Some(binding))
    }

    pub fn canonical(&self) -> String {
        let mut parts: Vec<&str> = Vec::with_capacity(5);
        if self.ctrl {
            parts.push("Ctrl");
        }
        if self.alt {
            parts.push("Alt");
        }
        if self.win {
            parts.push("Win");
        }
        if self.left_shift_only {
            parts.push("LeftShift");
        } else if self.shift {
            parts.push("Shift");
        }
        parts.push(vk_to_name(self.vk));
        parts.join("+")
    }
}

fn parse_key_vk(lower: &str) -> Option<u32> {
    if lower.len() == 1 {
        let b = lower.as_bytes()[0];
        if b.is_ascii_alphabetic() {
            return Some(b.to_ascii_uppercase() as u32);
        }
        if b.is_ascii_digit() {
            return Some(b as u32);
        }
    }
    match lower {
        "f1" => Some(VK_F1),
        "f2" => Some(VK_F1 + 1),
        "f3" => Some(VK_F1 + 2),
        "f4" => Some(VK_F1 + 3),
        "f5" => Some(VK_F1 + 4),
        "f6" => Some(VK_F1 + 5),
        "f7" => Some(VK_F1 + 6),
        "f8" => Some(VK_F1 + 7),
        "f9" => Some(VK_F1 + 8),
        "f10" => Some(VK_F1 + 9),
        "f11" => Some(VK_F1 + 10),
        "f12" => Some(VK_F12),
        "space" => Some(VK_SPACE),
        "enter" | "return" => Some(VK_RETURN),
        "tab" => Some(VK_TAB),
        "backspace" => Some(VK_BACK),
        "delete" | "del" => Some(VK_DELETE),
        "home" => Some(VK_HOME),
        "end" => Some(VK_END),
        "pageup" => Some(VK_PRIOR),
        "pagedown" => Some(VK_NEXT),
        "up" => Some(VK_UP),
        "down" => Some(VK_DOWN),
        "left" => Some(VK_LEFT),
        "right" => Some(VK_RIGHT),
        "backquote" | "`" => Some(VK_OEM_3),
        "minus" | "-" => Some(VK_OEM_MINUS),
        "equal" | "=" => Some(VK_OEM_PLUS),
        "bracketleft" | "[" => Some(VK_OEM_4),
        "bracketright" | "]" => Some(VK_OEM_6),
        "backslash" | "\\" => Some(VK_OEM_5),
        "semicolon" | ";" => Some(VK_OEM_1),
        "quote" | "'" => Some(VK_OEM_7),
        "comma" | "," => Some(VK_OEM_COMMA),
        "period" | "." => Some(VK_OEM_PERIOD),
        "slash" | "/" => Some(VK_OEM_2),
        "escape" | "esc" => Some(VK_ESCAPE),
        _ => None,
    }
}

fn vk_to_name(vk: u32) -> &'static str {
    match vk {
        0x41 => "A",
        0x42 => "B",
        0x43 => "C",
        0x44 => "D",
        0x45 => "E",
        0x46 => "F",
        0x47 => "G",
        0x48 => "H",
        0x49 => "I",
        0x4A => "J",
        0x4B => "K",
        0x4C => "L",
        0x4D => "M",
        0x4E => "N",
        0x4F => "O",
        0x50 => "P",
        0x51 => "Q",
        0x52 => "R",
        0x53 => "S",
        0x54 => "T",
        0x55 => "U",
        0x56 => "V",
        0x57 => "W",
        0x58 => "X",
        0x59 => "Y",
        0x5A => "Z",
        0x30 => "0",
        0x31 => "1",
        0x32 => "2",
        0x33 => "3",
        0x34 => "4",
        0x35 => "5",
        0x36 => "6",
        0x37 => "7",
        0x38 => "8",
        0x39 => "9",
        VK_F1 => "F1",
        0x71 => "F2",
        0x72 => "F3",
        0x73 => "F4",
        0x74 => "F5",
        0x75 => "F6",
        0x76 => "F7",
        0x77 => "F8",
        0x78 => "F9",
        0x79 => "F10",
        0x7A => "F11",
        VK_F12 => "F12",
        VK_SPACE => "Space",
        VK_RETURN => "Enter",
        VK_TAB => "Tab",
        VK_BACK => "Backspace",
        VK_DELETE => "Delete",
        VK_HOME => "Home",
        VK_END => "End",
        VK_PRIOR => "PageUp",
        VK_NEXT => "PageDown",
        VK_UP => "Up",
        VK_DOWN => "Down",
        VK_LEFT => "Left",
        VK_RIGHT => "Right",
        VK_OEM_3 => "Backquote",
        VK_OEM_MINUS => "Minus",
        VK_OEM_PLUS => "Equal",
        VK_OEM_4 => "BracketLeft",
        VK_OEM_6 => "BracketRight",
        VK_OEM_5 => "Backslash",
        VK_OEM_1 => "Semicolon",
        VK_OEM_7 => "Quote",
        VK_OEM_COMMA => "Comma",
        VK_OEM_PERIOD => "Period",
        VK_OEM_2 => "Slash",
        _ => "Unknown",
    }
}

/// Pure state machine for customizable global shortcut detection (unit-tested without Win32 hooks).
/// Supports dual decoupled bindings: continuous-voice toggle (`LeftShift+Z`) and
/// task-only stop (`LeftShift+X`).
pub struct ShortcutMatcher {
    binding: Option<ShortcutBinding>,
    task_binding: Option<ShortcutBinding>,
    suspended: bool,
    left_shift: bool,
    right_shift: bool,
    left_ctrl: bool,
    right_ctrl: bool,
    left_alt: bool,
    right_alt: bool,
    left_win: bool,
    right_win: bool,
    swallowed_vks: std::collections::HashSet<u32>,
}

impl Default for ShortcutMatcher {
    fn default() -> Self {
        Self::new_dual(
            Some(ShortcutBinding::default()),
            Some(ShortcutBinding::default_stop_task()),
        )
    }
}

impl ShortcutMatcher {
    pub fn new(binding: Option<ShortcutBinding>) -> Self {
        Self::new_dual(binding, None)
    }

    pub fn new_dual(binding: Option<ShortcutBinding>, task_binding: Option<ShortcutBinding>) -> Self {
        Self {
            binding,
            task_binding,
            suspended: false,
            left_shift: false,
            right_shift: false,
            left_ctrl: false,
            right_ctrl: false,
            left_alt: false,
            right_alt: false,
            left_win: false,
            right_win: false,
            swallowed_vks: std::collections::HashSet::new(),
        }
    }

    pub fn binding(&self) -> Option<ShortcutBinding> {
        self.binding
    }

    pub fn task_binding(&self) -> Option<ShortcutBinding> {
        self.task_binding
    }

    pub fn is_suspended(&self) -> bool {
        self.suspended
    }

    pub fn set_binding(&mut self, binding: Option<ShortcutBinding>) {
        self.binding = binding;
        self.swallowed_vks.clear();
    }

    pub fn set_task_binding(&mut self, binding: Option<ShortcutBinding>) {
        self.task_binding = binding;
        self.swallowed_vks.clear();
    }

    pub fn set_suspended(&mut self, suspended: bool) {
        self.suspended = suspended;
        if suspended {
            self.swallowed_vks.clear();
        }
    }

    pub fn handle(&mut self, vk: u32, is_down: bool, injected: bool) -> HookAction {
        self.handle_with_async_state(vk, is_down, injected, |_| None)
    }

    /// Reconciles tracked modifier flags against live OS key state when provided so
    /// missed key-ups across Secure Desktop (`Win+L`, UAC) can never leave modifiers stuck.
    pub fn handle_with_async_state<F>(&mut self, vk: u32, is_down: bool, injected: bool, async_down: F) -> HookAction
    where
        F: Fn(u32) -> Option<bool>,
    {
        match self.handle_multi_with_async_state(vk, is_down, injected, async_down) {
            MultiHookAction::PassThrough => HookAction::PassThrough,
            MultiHookAction::Swallow => HookAction::Swallow,
            MultiHookAction::TriggerAndSwallow(_) => HookAction::TriggerAndSwallow,
        }
    }

    pub fn handle_multi_with_async_state<F>(
        &mut self,
        vk: u32,
        is_down: bool,
        injected: bool,
        async_down: F,
    ) -> MultiHookAction
    where
        F: Fn(u32) -> Option<bool>,
    {
        if injected {
            return MultiHookAction::PassThrough;
        }
        match vk {
            VK_LSHIFT => {
                self.left_shift = is_down;
                return MultiHookAction::PassThrough;
            }
            VK_RSHIFT => {
                self.right_shift = is_down;
                return MultiHookAction::PassThrough;
            }
            VK_LCONTROL => {
                self.left_ctrl = is_down;
                return MultiHookAction::PassThrough;
            }
            VK_RCONTROL => {
                self.right_ctrl = is_down;
                return MultiHookAction::PassThrough;
            }
            VK_LMENU => {
                self.left_alt = is_down;
                return MultiHookAction::PassThrough;
            }
            VK_RMENU => {
                self.right_alt = is_down;
                return MultiHookAction::PassThrough;
            }
            VK_LWIN => {
                self.left_win = is_down;
                return MultiHookAction::PassThrough;
            }
            VK_RWIN => {
                self.right_win = is_down;
                return MultiHookAction::PassThrough;
            }
            _ => {}
        }

        if !is_down {
            if self.swallowed_vks.remove(&vk) {
                return MultiHookAction::Swallow;
            }
            return MultiHookAction::PassThrough;
        }

        if self.suspended {
            return MultiHookAction::PassThrough;
        }

        let candidates = [
            (TriggerKind::VoiceToggle, self.binding),
            (TriggerKind::StopTask, self.task_binding),
        ];
        if !candidates.iter().any(|(_, b)| b.is_some_and(|x| x.vk == vk)) {
            return MultiHookAction::PassThrough;
        }

        if self.swallowed_vks.contains(&vk) {
            // Swallow autorepeats of the already-triggered key even if the modifier was released first.
            return MultiHookAction::Swallow;
        }

        let reconcile_required = |tracked: &mut bool, key: u32| -> bool {
            match async_down(key) {
                Some(live) => {
                    if !live {
                        *tracked = false;
                    }
                    *tracked && live
                }
                None => *tracked,
            }
        };
        let reconcile_any = |tracked: &mut bool, key: u32| -> bool {
            match async_down(key) {
                Some(live) => {
                    if !live {
                        *tracked = false;
                    }
                    live
                }
                None => *tracked,
            }
        };

        let lshift_req = reconcile_required(&mut self.left_shift, VK_LSHIFT);
        let rshift_req = reconcile_required(&mut self.right_shift, VK_RSHIFT);
        let lctrl_req = reconcile_required(&mut self.left_ctrl, VK_LCONTROL);
        let rctrl_req = reconcile_required(&mut self.right_ctrl, VK_RCONTROL);
        let lalt_req = reconcile_required(&mut self.left_alt, VK_LMENU);
        let ralt_req = reconcile_required(&mut self.right_alt, VK_RMENU);
        let lwin_req = reconcile_required(&mut self.left_win, VK_LWIN);
        let rwin_req = reconcile_required(&mut self.right_win, VK_RWIN);

        let lshift_any = reconcile_any(&mut self.left_shift, VK_LSHIFT);
        let rshift_any = reconcile_any(&mut self.right_shift, VK_RSHIFT);
        let ctrl_any =
            reconcile_any(&mut self.left_ctrl, VK_LCONTROL) || reconcile_any(&mut self.right_ctrl, VK_RCONTROL);
        let alt_any = reconcile_any(&mut self.left_alt, VK_LMENU) || reconcile_any(&mut self.right_alt, VK_RMENU);
        let win_any = reconcile_any(&mut self.left_win, VK_LWIN) || reconcile_any(&mut self.right_win, VK_RWIN);

        for (kind, slot) in candidates {
            let Some(binding) = slot else {
                continue;
            };
            if vk != binding.vk {
                continue;
            }
            let ctrl_ok = if binding.ctrl {
                lctrl_req || rctrl_req
            } else {
                !ctrl_any
            };
            let alt_ok = if binding.alt { lalt_req || ralt_req } else { !alt_any };
            let win_ok = if binding.win { lwin_req || rwin_req } else { !win_any };
            let shift_ok = if binding.left_shift_only {
                lshift_req && !rshift_any
            } else if binding.shift {
                lshift_req || rshift_req
            } else {
                !lshift_any && !rshift_any
            };
            if ctrl_ok && alt_ok && win_ok && shift_ok {
                self.swallowed_vks.insert(vk);
                return MultiHookAction::TriggerAndSwallow(kind);
            }
        }
        MultiHookAction::PassThrough
    }
}

/// Lock-free packing for a `ShortcutBinding` into a single `u64` atomic slot.
const PACK_PRESENT: u64 = 1 << 63;
const PACK_CTRL: u64 = 1 << 32;
const PACK_ALT: u64 = 1 << 33;
const PACK_WIN: u64 = 1 << 34;
const PACK_SHIFT: u64 = 1 << 35;
const PACK_LEFT_SHIFT_ONLY: u64 = 1 << 36;

pub fn pack_binding(binding: Option<ShortcutBinding>) -> u64 {
    let Some(b) = binding else {
        return 0;
    };
    let mut v = PACK_PRESENT | u64::from(b.vk);
    if b.ctrl {
        v |= PACK_CTRL;
    }
    if b.alt {
        v |= PACK_ALT;
    }
    if b.win {
        v |= PACK_WIN;
    }
    if b.shift {
        v |= PACK_SHIFT;
    }
    if b.left_shift_only {
        v |= PACK_LEFT_SHIFT_ONLY;
    }
    v
}

pub fn unpack_binding(raw: u64) -> Option<ShortcutBinding> {
    if (raw & PACK_PRESENT) == 0 {
        return None;
    }
    Some(ShortcutBinding {
        vk: (raw & 0xFFFF_FFFF) as u32,
        ctrl: (raw & PACK_CTRL) != 0,
        alt: (raw & PACK_ALT) != 0,
        win: (raw & PACK_WIN) != 0,
        shift: (raw & PACK_SHIFT) != 0,
        left_shift_only: (raw & PACK_LEFT_SHIFT_ONLY) != 0,
    })
}

fn is_modifier_for_binding(vk: u32, b: ShortcutBinding) -> bool {
    match vk {
        VK_LSHIFT => b.left_shift_only || b.shift,
        VK_RSHIFT => b.shift && !b.left_shift_only,
        VK_LCONTROL | VK_RCONTROL => b.ctrl,
        VK_LMENU | VK_RMENU => b.alt,
        VK_LWIN | VK_RWIN => b.win,
        _ => false,
    }
}

fn is_any_exempt_modifier(vk: u32, voice: Option<ShortcutBinding>, task: Option<ShortcutBinding>) -> bool {
    voice.is_some_and(|b| is_modifier_for_binding(vk, b)) || task.is_some_and(|b| is_modifier_for_binding(vk, b))
}

fn is_any_exempt_trigger(vk: u32, voice: Option<ShortcutBinding>, task: Option<ShortcutBinding>) -> bool {
    voice.is_some_and(|b| b.vk == vk) || task.is_some_and(|b| b.vk == vk)
}

static EXEMPT_EPOCH: OnceLock<Instant> = OnceLock::new();
static EXEMPT_VOICE_PACKED: AtomicU64 = AtomicU64::new(0);
static EXEMPT_TASK_PACKED: AtomicU64 = AtomicU64::new(0);
static EXEMPT_PREFIX_SINCE_MS: AtomicU64 = AtomicU64::new(0);
static EXEMPT_TRIGGERED_UNTIL_MS: AtomicU64 = AtomicU64::new(0);

fn exempt_now_ms() -> u64 {
    // 1-based ms so 0 unambiguously means "unset".
    EXEMPT_EPOCH.get_or_init(Instant::now).elapsed().as_millis() as u64 + 1
}

/// Publish active global shortcuts to the lock-free Drive takeover exemption registry.
pub fn set_drive_exempt_bindings(voice: Option<ShortcutBinding>, task: Option<ShortcutBinding>) {
    EXEMPT_VOICE_PACKED.store(pack_binding(voice), Ordering::Release);
    EXEMPT_TASK_PACKED.store(pack_binding(task), Ordering::Release);
    EXEMPT_PREFIX_SINCE_MS.store(0, Ordering::Release);
}

/// Record synchronously inside the shortcut hook that an exempted global shortcut fired,
/// holding Drive takeover exemption across the modifier/key release window (800 ms).
pub fn note_drive_exempt_triggered() {
    note_drive_exempt_triggered_at(exempt_now_ms(), &EXEMPT_PREFIX_SINCE_MS, &EXEMPT_TRIGGERED_UNTIL_MS);
}

pub fn note_drive_exempt_triggered_at(now_ms: u64, prefix_since: &AtomicU64, triggered_until: &AtomicU64) {
    prefix_since.store(0, Ordering::Release);
    triggered_until.store(now_ms.saturating_add(DRIVE_EXEMPT_TRIGGER_CAP_MS), Ordering::Release);
}

/// Returns true while an exempted global shortcut prefix or post-trigger
/// modifier release grace window is active (so Drive pumps can avoid false takeover).
pub fn exempt_modifier_held() -> bool {
    let now_ms = exempt_now_ms();
    let until = EXEMPT_TRIGGERED_UNTIL_MS.load(Ordering::Acquire);
    if until != 0 && now_ms <= until {
        return true;
    }
    let prefix = EXEMPT_PREFIX_SINCE_MS.load(Ordering::Acquire);
    prefix != 0 && now_ms.saturating_sub(prefix) <= DRIVE_EXEMPT_PREFIX_GRACE_MS
}

/// Live physical modifier key snapshot used to match global shortcuts directly
/// inside `win::monitor::keyboard` even when Win32 LIFO `WH_KEYBOARD_LL` hook
/// ordering invokes the Drive monitor BEFORE the shortcut hook fires.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct LiveModifiers {
    pub ctrl: bool,
    pub alt: bool,
    pub win: bool,
    pub lshift: bool,
    pub rshift: bool,
}

impl LiveModifiers {
    pub fn matches(self, b: ShortcutBinding) -> bool {
        let shift_ok = if b.left_shift_only {
            self.lshift && !self.rshift
        } else if b.shift {
            self.lshift || self.rshift
        } else {
            !self.lshift && !self.rshift
        };
        shift_ok && self.ctrl == b.ctrl && self.alt == b.alt && self.win == b.win
    }

    pub fn any_required_held(self, voice: Option<ShortcutBinding>, task: Option<ShortcutBinding>) -> bool {
        let check = |b: ShortcutBinding| {
            (b.ctrl && self.ctrl)
                || (b.alt && self.alt)
                || (b.win && self.win)
                || (b.left_shift_only && self.lshift)
                || (b.shift && (self.lshift || self.rshift))
        };
        voice.is_some_and(check) || task.is_some_and(check)
    }
}

#[cfg(windows)]
fn read_live_modifiers() -> LiveModifiers {
    use windows::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;
    // SAFETY: plain read-only OS keyboard state queries.
    let held = |vk: u32| unsafe { GetAsyncKeyState(vk as i32) < 0 };
    LiveModifiers {
        ctrl: held(VK_LCONTROL) || held(VK_RCONTROL),
        alt: held(VK_LMENU) || held(VK_RMENU),
        win: held(VK_LWIN) || held(VK_RWIN),
        lshift: held(VK_LSHIFT),
        rshift: held(VK_RSHIFT),
    }
}

#[cfg(not(windows))]
fn read_live_modifiers() -> LiveModifiers {
    LiveModifiers::default()
}

/// Lock-free check called from `win::monitor::keyboard` to exempt StarDive's own
/// voice/task shortcut prefix (350 ms), direct trigger under Win32 LIFO hook
/// ordering, and post-trigger release (800 ms) from triggering Drive physical
/// takeover. `Esc` is NEVER exempt.
pub fn should_exempt_drive_key(vk: u32, is_down: bool) -> bool {
    should_exempt_drive_key_with_mods_at(
        vk,
        is_down,
        read_live_modifiers(),
        exempt_now_ms(),
        unpack_binding(EXEMPT_VOICE_PACKED.load(Ordering::Acquire)),
        unpack_binding(EXEMPT_TASK_PACKED.load(Ordering::Acquire)),
        &EXEMPT_PREFIX_SINCE_MS,
        &EXEMPT_TRIGGERED_UNTIL_MS,
    )
}

pub fn should_exempt_drive_key_at(
    vk: u32,
    is_down: bool,
    now_ms: u64,
    voice: Option<ShortcutBinding>,
    task: Option<ShortcutBinding>,
    prefix_since: &AtomicU64,
    triggered_until: &AtomicU64,
) -> bool {
    should_exempt_drive_key_with_mods_at(
        vk,
        is_down,
        LiveModifiers::default(),
        now_ms,
        voice,
        task,
        prefix_since,
        triggered_until,
    )
}

#[allow(clippy::too_many_arguments)]
pub fn should_exempt_drive_key_with_mods_at(
    vk: u32,
    is_down: bool,
    live_mods: LiveModifiers,
    now_ms: u64,
    voice: Option<ShortcutBinding>,
    task: Option<ShortcutBinding>,
    prefix_since: &AtomicU64,
    triggered_until: &AtomicU64,
) -> bool {
    if vk == VK_ESCAPE || (voice.is_none() && task.is_none()) {
        return false;
    }
    let is_mod = is_any_exempt_modifier(vk, voice, task);
    let is_trig = is_any_exempt_trigger(vk, voice, task);

    // Direct match on trigger key-down (handles Win32 LIFO WH_KEYBOARD_LL order
    // where `win::monitor::keyboard` executes before the global shortcut hook).
    if is_down && is_trig {
        let matched = voice.is_some_and(|b| b.vk == vk && live_mods.matches(b))
            || task.is_some_and(|b| b.vk == vk && live_mods.matches(b));
        if matched {
            prefix_since.store(0, Ordering::Release);
            triggered_until.store(now_ms.saturating_add(DRIVE_EXEMPT_TRIGGER_CAP_MS), Ordering::Release);
            return true;
        }
    }

    let until = triggered_until.load(Ordering::Acquire);
    if until != 0 {
        if now_ms <= until && ((!is_down && (is_mod || is_trig)) || (is_down && is_mod)) {
            if !is_down && is_mod {
                // Only clear post-trigger suppression once every required modifier
                // of the active exempt shortcuts is released (matching Mac `effective == 0`).
                let mut remaining = live_mods;
                match vk {
                    VK_LSHIFT => remaining.lshift = false,
                    VK_RSHIFT => remaining.rshift = false,
                    VK_LCONTROL | VK_RCONTROL => remaining.ctrl = false,
                    VK_LMENU | VK_RMENU => remaining.alt = false,
                    VK_LWIN | VK_RWIN => remaining.win = false,
                    _ => {}
                }
                if !remaining.any_required_held(voice, task) {
                    triggered_until.store(0, Ordering::Release);
                }
            } else if !is_down && is_trig {
                let is_modless =
                    |b: ShortcutBinding| b.vk == vk && !b.ctrl && !b.alt && !b.win && !b.shift && !b.left_shift_only;
                if (voice.is_some_and(is_modless) || task.is_some_and(is_modless))
                    && !live_mods.any_required_held(voice, task)
                {
                    triggered_until.store(0, Ordering::Release);
                }
            }
            return true;
        }
        if now_ms > until {
            triggered_until.store(0, Ordering::Release);
        }
    }

    if is_mod {
        if is_down {
            let started = match prefix_since.compare_exchange(0, now_ms, Ordering::AcqRel, Ordering::Acquire) {
                Ok(_) => now_ms,
                Err(existing) => existing,
            };
            return now_ms.saturating_sub(started) <= DRIVE_EXEMPT_PREFIX_GRACE_MS;
        } else {
            prefix_since.store(0, Ordering::Release);
            return true;
        }
    }

    // Any non-modifier key cancels prefix grace and any stale post-trigger window
    // so typing normal keys takes over immediately.
    prefix_since.store(0, Ordering::Release);
    triggered_until.store(0, Ordering::Release);
    false
}

/// Race-free pre-start staging slot for `set_binding` / `set_task_binding` / `set_suspended`
/// calls that arrive from the WebView before the OS hook installs `HOOK_STATE`.
pub struct PendingShortcutConfig {
    inner: Mutex<PendingInner>,
}

struct PendingInner {
    /// `None` = no override yet (use default); `Some(b)` = explicit override (`Some(None)` disables).
    binding: Option<Option<ShortcutBinding>>,
    task_binding: Option<Option<ShortcutBinding>>,
    suspended: Option<bool>,
}

impl PendingShortcutConfig {
    pub const fn new() -> Self {
        Self {
            inner: Mutex::new(PendingInner {
                binding: None,
                task_binding: None,
                suspended: None,
            }),
        }
    }

    /// Apply `binding` to an already-started hook via `apply_live`, or stage it
    /// atomically under the same lock so `init_matcher` never misses it.
    pub fn set_or_stage_binding<F>(&self, binding: Option<ShortcutBinding>, apply_live: F)
    where
        F: FnOnce(Option<ShortcutBinding>) -> bool,
    {
        let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        if !apply_live(binding) {
            guard.binding = Some(binding);
        }
    }

    /// Apply `task_binding` to an already-started hook via `apply_live`, or stage it
    /// atomically under the same lock.
    pub fn set_or_stage_task_binding<F>(&self, binding: Option<ShortcutBinding>, apply_live: F)
    where
        F: FnOnce(Option<ShortcutBinding>) -> bool,
    {
        let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        if !apply_live(binding) {
            guard.task_binding = Some(binding);
        }
    }

    /// Apply `suspended` to an already-started hook via `apply_live`, or stage it
    /// atomically under the same lock.
    pub fn set_or_stage_suspended<F>(&self, suspended: bool, apply_live: F)
    where
        F: FnOnce(bool) -> bool,
    {
        let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        if !apply_live(suspended) {
            guard.suspended = Some(suspended);
        }
    }

    /// Consume any staged binding/suspended state and pass the initialized
    /// [`ShortcutMatcher`] into `install` while still holding the lock (zero TOCTOU).
    pub fn init_matcher<R, F>(&self, install: F) -> R
    where
        F: FnOnce(ShortcutMatcher) -> R,
    {
        let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let initial_voice = match guard.binding.take() {
            Some(explicit) => explicit,
            None => Some(ShortcutBinding::default()),
        };
        let initial_task = match guard.task_binding.take() {
            Some(explicit) => explicit,
            None => Some(ShortcutBinding::default_stop_task()),
        };
        let mut matcher = ShortcutMatcher::new_dual(initial_voice, initial_task);
        if let Some(suspended) = guard.suspended.take() {
            matcher.set_suspended(suspended);
        }
        install(matcher)
    }
}

impl Default for PendingShortcutConfig {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const VK_Z: u32 = b'Z' as u32;
    const VK_V: u32 = b'V' as u32;

    #[test]
    fn parse_validates_and_normalizes_bindings_and_blocks_system_shortcuts() {
        assert_eq!(ShortcutBinding::parse("").unwrap(), None);
        let def = ShortcutBinding::parse("LeftShift+Z").unwrap().unwrap();
        assert_eq!(def, ShortcutBinding::default());
        assert_eq!(def.canonical(), "LeftShift+Z");

        let custom = ShortcutBinding::parse("alt+ctrl+v").unwrap().unwrap();
        assert_eq!(custom.canonical(), "Ctrl+Alt+V");

        // LeftShift combined with Ctrl normalizes to standard Shift.
        let combo = ShortcutBinding::parse("Ctrl+LeftShift+K").unwrap().unwrap();
        assert_eq!(combo.canonical(), "Ctrl+Shift+K");
        assert!(!combo.left_shift_only);
        assert!(combo.shift);

        let fn_key = ShortcutBinding::parse("f8").unwrap().unwrap();
        assert_eq!(fn_key.canonical(), "F8");

        // Unsafe / conflicting / system / virtual-desktop bindings must be rejected.
        for bad in [
            "Z",
            "Shift+Z",
            "Ctrl+Shift+Space",
            "Ctrl+Esc",
            "Ctrl+C",
            "ctrl+v",
            "Ctrl+X",
            "Ctrl+Z",
            "Ctrl+Shift+Z",
            "Ctrl+LeftShift+Z",
            "Ctrl+Alt+Delete",
            "Ctrl+Alt+Del",
            "Alt+F4",
            "Alt+Tab",
            "Win+L",
            "Win+D",
            "Win+Shift+S",
            "Win+Space",
            "Ctrl+Win+Left",
            "Ctrl+Win+Right",
            "Ctrl+Win+D",
            "Ctrl+Win+F4",
            "Win+Ctrl+Left",
        ] {
            assert!(
                ShortcutBinding::parse(bad).is_err(),
                "expected system/unsafe shortcut to be rejected: {bad}"
            );
        }
    }

    #[test]
    fn pending_config_preserves_pre_start_custom_and_cleared_bindings() {
        // 1. Custom binding staged before start() is applied when matcher initializes.
        let pending = PendingShortcutConfig::new();
        let custom = ShortcutBinding::parse("Ctrl+Alt+V").unwrap();
        pending.set_or_stage_binding(custom, |_| false);
        pending.set_or_stage_suspended(true, |_| false);

        let matcher = pending.init_matcher(|m| m);
        assert_eq!(matcher.binding(), custom);
        assert!(matcher.is_suspended());

        // 2. Explicitly cleared binding ("") staged before start() disables shortcut (does not fall back to LeftShift+Z).
        let pending_clear = PendingShortcutConfig::new();
        pending_clear.set_or_stage_binding(None, |_| false);
        let mut cleared = pending_clear.init_matcher(|m| m);
        assert_eq!(cleared.binding(), None);
        assert_eq!(cleared.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(cleared.handle(VK_Z, true, false), HookAction::PassThrough);

        // 3. No pre-start override falls back to default LeftShift+Z.
        let pending_default = PendingShortcutConfig::new();
        let def = pending_default.init_matcher(|m| m);
        assert_eq!(def.binding(), Some(ShortcutBinding::default()));
        assert!(!def.is_suspended());
    }

    #[test]
    fn left_shift_z_and_custom_bindings_match_expected_hook_actions() {
        let mut m = ShortcutMatcher::default();
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);

        m.set_binding(ShortcutBinding::parse("Ctrl+Alt+V").unwrap());
        assert_eq!(m.handle(VK_RCONTROL, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LMENU, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_V, true, false), HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_V, false, false), HookAction::Swallow);
    }

    #[test]
    fn dual_shortcuts_distinguish_voice_toggle_from_stop_task_and_drive_exemption_window() {
        const VK_X: u32 = b'X' as u32;
        const VK_A: u32 = b'A' as u32;
        let mut m = ShortcutMatcher::default();
        assert_eq!(m.binding(), Some(ShortcutBinding::default()));
        assert_eq!(m.task_binding(), Some(ShortcutBinding::default_stop_task()));

        // LeftShift+Z triggers VoiceToggle; LeftShift+X triggers StopTask.
        assert_eq!(
            m.handle_multi_with_async_state(VK_LSHIFT, true, false, |_| None),
            MultiHookAction::PassThrough
        );
        assert_eq!(
            m.handle_multi_with_async_state(VK_Z, true, false, |_| None),
            MultiHookAction::TriggerAndSwallow(TriggerKind::VoiceToggle)
        );
        assert_eq!(
            m.handle_multi_with_async_state(VK_Z, false, false, |_| None),
            MultiHookAction::Swallow
        );
        assert_eq!(
            m.handle_multi_with_async_state(VK_X, true, false, |_| None),
            MultiHookAction::TriggerAndSwallow(TriggerKind::StopTask)
        );
        assert_eq!(
            m.handle_multi_with_async_state(VK_X, false, false, |_| None),
            MultiHookAction::Swallow
        );
        assert_eq!(
            m.handle_multi_with_async_state(VK_LSHIFT, false, false, |_| None),
            MultiHookAction::PassThrough
        );

        // Lock-free Drive takeover exemption: 350ms prefix grace, 800ms post-trigger cap,
        // Esc never exempt, RightShift not exempt for LeftShift-only, normal keys break prefix.
        let voice = Some(ShortcutBinding::default());
        let task = Some(ShortcutBinding::default_stop_task());
        assert_eq!(unpack_binding(pack_binding(voice)), voice);
        assert_eq!(unpack_binding(pack_binding(task)), task);
        assert_eq!(unpack_binding(pack_binding(None)), None);

        let prefix = AtomicU64::new(0);
        let triggered = AtomicU64::new(0);

        // LeftShift pressed at t=1000 -> exempt within 350ms grace.
        assert!(should_exempt_drive_key_at(
            VK_LSHIFT, true, 1000, voice, task, &prefix, &triggered
        ));
        assert!(should_exempt_drive_key_at(
            VK_LSHIFT, true, 1300, voice, task, &prefix, &triggered
        ));
        // Held beyond 350ms without pressing Z/X -> no longer exempt (user takeover fires).
        assert!(!should_exempt_drive_key_at(
            VK_LSHIFT, true, 1400, voice, task, &prefix, &triggered
        ));
        // RightShift is NOT exempt for LeftShift-only bindings.
        assert!(!should_exempt_drive_key_at(
            VK_RSHIFT, true, 1050, voice, task, &prefix, &triggered
        ));
        // Esc is NEVER exempt even during triggered window.
        note_drive_exempt_triggered_at(2000, &prefix, &triggered);
        assert!(!should_exempt_drive_key_at(
            VK_ESCAPE, true, 2050, voice, task, &prefix, &triggered
        ));
        // Trigger key and LeftShift release within 800ms post-trigger window ARE exempt.
        assert!(should_exempt_drive_key_at(
            VK_Z, false, 2100, voice, task, &prefix, &triggered
        ));
        assert!(should_exempt_drive_key_at(
            VK_LSHIFT, false, 2150, voice, task, &prefix, &triggered
        ));
        // After modifier key-up clears triggered window, normal key is not exempt.
        assert!(!should_exempt_drive_key_at(
            VK_A, true, 2200, voice, task, &prefix, &triggered
        ));

        // LIFO WH_KEYBOARD_LL order: monitor sees trigger key-down BEFORE shortcut hook calls note_drive_exempt_triggered().
        let p2 = AtomicU64::new(0);
        let t2 = AtomicU64::new(0);
        let lshift_held = LiveModifiers {
            lshift: true,
            ..Default::default()
        };
        assert!(should_exempt_drive_key_with_mods_at(
            VK_LSHIFT,
            true,
            lshift_held,
            3000,
            voice,
            task,
            &p2,
            &t2
        ));
        assert!(
            should_exempt_drive_key_with_mods_at(VK_Z, true, lshift_held, 3050, voice, task, &p2, &t2),
            "LeftShift+Z trigger key-down must be exempt even before shortcut hook fires"
        );
        assert!(t2.load(Ordering::Acquire) > 3050);

        // Multi-modifier shortcut (Ctrl+Alt+V): releasing Ctrl while Alt is still held keeps triggered window alive.
        let multi = ShortcutBinding::parse("Ctrl+Alt+V").unwrap();
        let p3 = AtomicU64::new(0);
        let t3 = AtomicU64::new(0);
        let ctrl_alt = LiveModifiers {
            ctrl: true,
            alt: true,
            ..Default::default()
        };
        assert!(should_exempt_drive_key_with_mods_at(
            'V' as u32, true, ctrl_alt, 4000, multi, None, &p3, &t3
        ));
        assert!(should_exempt_drive_key_with_mods_at(
            VK_LCONTROL,
            false,
            ctrl_alt,
            4050,
            multi,
            None,
            &p3,
            &t3
        ));
        assert!(
            t3.load(Ordering::Acquire) != 0,
            "releasing first modifier must not clear triggered window while Alt is still held"
        );
        let alt_only = LiveModifiers {
            alt: true,
            ..Default::default()
        };
        assert!(should_exempt_drive_key_with_mods_at(
            VK_LMENU, false, alt_only, 4100, multi, None, &p3, &t3
        ));
        assert_eq!(t3.load(Ordering::Acquire), 0);

        // Modifier-less shortcut (F8) + LeftShift+X: releasing F8 clears triggered_until,
        // and plain 'X' key-down without LeftShift is NOT exempted.
        let f8 = ShortcutBinding::parse("F8").unwrap();
        let p4 = AtomicU64::new(0);
        let t4 = AtomicU64::new(0);
        let no_mods = LiveModifiers::default();
        assert!(should_exempt_drive_key_with_mods_at(
            VK_F1 + 7,
            true,
            no_mods,
            5000,
            f8,
            task,
            &p4,
            &t4
        ));
        assert!(t4.load(Ordering::Acquire) > 5000);
        // Unmatched plain 'X' down while F8 still held must NOT be exempted.
        assert!(!should_exempt_drive_key_with_mods_at(
            'X' as u32, true, no_mods, 5020, f8, task, &p4, &t4
        ));
        // Re-trigger F8 and release F8 -> clears triggered_until immediately.
        assert!(should_exempt_drive_key_with_mods_at(
            VK_F1 + 7,
            true,
            no_mods,
            5100,
            f8,
            task,
            &p4,
            &t4
        ));
        assert!(should_exempt_drive_key_with_mods_at(
            VK_F1 + 7,
            false,
            no_mods,
            5150,
            f8,
            task,
            &p4,
            &t4
        ));
        assert_eq!(t4.load(Ordering::Acquire), 0);
    }
}
