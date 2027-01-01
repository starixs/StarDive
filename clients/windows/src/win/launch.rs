//! Drive-only target activation (`CAP-OPEN-01`):
//! 1. Validated `http`/`https`/`mailto` URLs (in last-opened or default browser / registered mail client)
//! 2. Well-known user folders and verified existing plain directories (via `%SystemRoot%\explorer.exe`)
//! 3. Multi-ID installed apps (`shell:AppsFolder` + Registry `App Paths` + multi-locale PE metadata)
//! 4. Visible running desktop window fallback (`Identity` > `Localized`, ties fail closed as `ambiguous_app`)
//!
//! Never executes `cmd.exe`, `ShellExecute`, or unverified model-supplied paths/command lines.
use super::{catalog, input, monitor, probe};
use crate::catalog as app_catalog;
use std::collections::HashMap;
use std::path::Path;
use std::time::{Duration, Instant};
use windows::Win32::Foundation::{HWND, LPARAM, POINT, WPARAM};
use windows::Win32::System::Com::{CLSCTX_LOCAL_SERVER, CoCreateInstance};
use windows::Win32::System::Threading::{AttachThreadInput, GetCurrentThreadId};
use windows::Win32::UI::Shell::{AO_NONE, ApplicationActivationManager, IApplicationActivationManager};
use windows::Win32::UI::WindowsAndMessaging::{
    AllowSetForegroundWindow, BringWindowToTop, GA_ROOTOWNER, GWL_STYLE, GetAncestor, GetCursorPos,
    GetForegroundWindow, GetWindowLongPtrW, GetWindowThreadProcessId, IsIconic, SMTO_ABORTIFHUNG, SMTO_NORMAL,
    SW_RESTORE, SW_SHOW, SendMessageTimeoutW, SetForegroundWindow, ShowWindowAsync, WM_NULL, WS_CAPTION, WS_SYSMENU,
};
use windows::core::{HSTRING, PCWSTR};

#[derive(Clone, Debug, PartialEq)]
enum App {
    Desktop(String),
    Packaged(String),
    Folder(String),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(super) enum OpenKind {
    App,
    Url,
    Draft,
    Folder,
}

pub(super) enum LastBrowserUpdate {
    Keep,
    Set(String),
    Clear,
}

/// Unified client-side foreground activation wait budget for all app launches
/// (desktop `.exe` and packaged/UWP apps alike, 1:1 with macOS `Executor.performOpen` 5 s).
pub(super) const OPEN_ACTIVATION_WAIT: Duration = Duration::from_secs(5);

pub(super) struct ActivateOutcome {
    pub(super) activation: Option<Activation>,
    pub(super) last_browser_update: LastBrowserUpdate,
    pub(super) kind: OpenKind,
    pub(super) opened_bundle: Option<String>,
}

fn opened_bundle_for_app(app: &App) -> Option<String> {
    match app {
        App::Packaged(id) => {
            let trimmed = id.trim();
            (!trimmed.is_empty() && trimmed.len() <= 255).then(|| trimmed.to_owned())
        }
        App::Desktop(path) => Path::new(path)
            .file_name()
            .and_then(|s| s.to_str())
            .map(|s| s.trim().to_ascii_lowercase())
            .filter(|s| !s.is_empty() && s.len() <= 255),
        App::Folder(_) => None,
    }
}

fn valid_name(s: &str) -> bool {
    let s = s.trim();
    !s.is_empty()
        && s.len() <= 160
        && !s.starts_with(['-', '.'])
        && !s.contains(['\\', '/', ':', '"', '<', '>', '|', '?', '*'])
        && !s.chars().any(char::is_control)
}

#[cfg(test)]
fn local_exe(path: &str) -> bool {
    app_catalog::is_local_exe(path)
}

#[cfg(test)]
fn benign_shortcut_args(args: &str) -> bool {
    catalog::benign_shortcut_args(args)
}

fn is_plain_dir(path: &str) -> bool {
    use std::os::windows::fs::MetadataExt;
    use std::path::{Component, PathBuf};
    let p = Path::new(path);
    let mut cur = PathBuf::new();
    let mut saw_non_root = false;
    for comp in p.components() {
        match comp {
            Component::Prefix(_) | Component::RootDir => cur.push(comp.as_os_str()),
            Component::Normal(seg) => {
                cur.push(seg);
                saw_non_root = true;
                let Ok(meta) = cur.symlink_metadata() else {
                    return false;
                };
                if !meta.is_dir() || (meta.file_attributes() & 0x400) != 0 {
                    return false;
                }
            }
            Component::CurDir | Component::ParentDir => return false,
        }
    }
    if !saw_non_root {
        return p
            .symlink_metadata()
            .is_ok_and(|m| m.is_dir() && (m.file_attributes() & 0x400) == 0);
    }
    true
}

fn is_explorer_folder_window(h: HWND) -> bool {
    matches!(probe::class_name(h).as_str(), "CabinetWClass" | "ExploreWClass")
}

fn is_shell_window_class(class: &str) -> bool {
    matches!(
        class,
        "Shell_TrayWnd"
            | "Shell_SecondaryTrayWnd"
            | "Progman"
            | "WorkerW"
            | "NotifyIconOverflowWindow"
            | "TopLevelWindowForOverflowXamlIsland"
    )
}

fn find_running_app(
    name: &str,
    query_kind: &'static str,
    entries: &[app_catalog::CatalogEntry],
    browser: Option<&app_catalog::DefaultBrowser>,
) -> Result<App, String> {
    let mut matches: Vec<(String, app_catalog::MatchTier)> = Vec::new();
    let mut apps_by_key: HashMap<String, App> = HashMap::new();
    let self_pid = std::process::id();
    for w in probe::raw_windows() {
        if !w.visible
            || w.tool
            || w.cloaked
            || w.bounds[2] <= w.bounds[0]
            || w.bounds[3] <= w.bounds[1]
            || is_shell_window_class(&w.class)
        {
            continue;
        }
        let h = probe::hwnd(w.hwnd);
        let (owner_pid, _) = probe::owner_of(h);
        if owner_pid == 0 || owner_pid == self_pid {
            continue;
        }
        let Some(image_path) = probe::image_path(owner_pid) else {
            continue;
        };
        let package_app_id = probe::package_app_id(owner_pid);
        if package_app_id.is_none() && !app_catalog::is_local_exe(&image_path) {
            continue;
        }
        let (product_names, file_descriptions) = catalog::all_version_names_cached(&image_path);
        let Some(tier) = app_catalog::classify_process_multi(
            name,
            &image_path,
            package_app_id.as_deref(),
            &product_names,
            &file_descriptions,
            browser,
            entries,
        ) else {
            continue;
        };
        let key = app_catalog::canonical_app_key(&image_path, package_app_id.as_deref());
        apps_by_key.entry(key.clone()).or_insert_with(|| match package_app_id {
            Some(id) => App::Packaged(id),
            None => App::Desktop(image_path),
        });
        matches.push((key, tier));
    }
    match app_catalog::decide_unique_app_lookup(matches) {
        app_catalog::UniqueApp::Found(key) => apps_by_key.remove(&key).ok_or_else(|| "open_not_found".to_string()),
        app_catalog::UniqueApp::Ambiguous => {
            input::record_diag_line(&app_catalog::format_open_diag(
                "ambiguous_app",
                query_kind,
                "running",
                entries.len(),
                browser.is_some(),
            ));
            Err("ambiguous_app".into())
        }
        app_catalog::UniqueApp::NotFound => {
            input::record_diag_line(&app_catalog::format_open_diag(
                "open_not_found",
                query_kind,
                "running",
                entries.len(),
                browser.is_some(),
            ));
            Err("open_not_found".into())
        }
    }
}

fn find(name: &str) -> Result<App, String> {
    let name = name.trim();
    let query_kind = app_catalog::classify_open_query_kind(name);
    let entries = catalog::apps_folder_cached();
    let browser = catalog::default_browser_cached();
    if !valid_name(name) {
        input::record_diag_line(&app_catalog::format_open_diag(
            "open_not_found",
            query_kind,
            "validate",
            entries.len(),
            browser.is_some(),
        ));
        return Err("open_not_found".into());
    }
    match app_catalog::lookup_catalog(name, &entries, browser.as_ref()) {
        app_catalog::CatalogLookup::Found(app_catalog::ResolvedTarget::Desktop(path)) => Ok(App::Desktop(path)),
        app_catalog::CatalogLookup::Found(app_catalog::ResolvedTarget::Packaged(id)) => Ok(App::Packaged(id)),
        app_catalog::CatalogLookup::Ambiguous => {
            input::record_diag_line(&app_catalog::format_open_diag(
                "ambiguous_app",
                query_kind,
                "catalog",
                entries.len(),
                browser.is_some(),
            ));
            Err("ambiguous_app".into())
        }
        app_catalog::CatalogLookup::NotFound => find_running_app(name, query_kind, &entries, browser.as_ref()),
    }
}

const OPEN_JITTER_PX: i64 = 24;

#[derive(Clone, Copy)]
struct LaunchEpoch {
    input: u64,
    motion: u64,
    cursor: Option<(i32, i32)>,
}

fn current_cursor_pos() -> Option<(i32, i32)> {
    let mut pt = POINT::default();
    // SAFETY: read-only query of the current desktop cursor coordinates.
    unsafe { GetCursorPos(&mut pt).ok().map(|()| (pt.x, pt.y)) }
}

fn launch_motion_allowed(start: Option<(i32, i32)>, current: Option<(i32, i32)>) -> bool {
    let (Some((sx, sy)), Some((cx, cy))) = (start, current) else {
        return false;
    };
    let dx = i64::from(cx) - i64::from(sx);
    let dy = i64::from(cy) - i64::from(sy);
    dx * dx + dy * dy <= OPEN_JITTER_PX * OPEN_JITTER_PX
}

fn is_default_browser_path(path: &str) -> bool {
    catalog::default_browser_cached()
        .as_ref()
        .is_some_and(|b| desktop_image(&b.exe_path, path) || desktop_image(path, &b.exe_path))
}

fn check(epoch: LaunchEpoch) -> Result<(), String> {
    super::interrupt::check()?;
    let Some((input, motion)) = monitor::motion_epoch() else {
        return Err("mode_unavailable: stopped".into());
    };
    if input != epoch.input {
        return Err("stale_context: user input during launch".into());
    }
    if motion != epoch.motion && !launch_motion_allowed(epoch.cursor, current_cursor_pos()) {
        return Err("stale_context: user pointer motion during launch".into());
    }
    Ok(())
}

// Some installed launchers forward to a same-named executable in their own app directory.
// Bind only the exact installed path pair, with no reparse-point redirection.
fn desktop_image(registered: &str, running: &str) -> bool {
    if registered.eq_ignore_ascii_case(running) {
        return true;
    }
    let launcher = Path::new(registered);
    let (Some(parent), Some(file)) = (launcher.parent(), launcher.file_name()) else {
        return false;
    };
    let dir = parent.join("app");
    let worker = dir.join(file);
    if !worker.as_os_str().to_string_lossy().eq_ignore_ascii_case(running) {
        return false;
    }
    use std::os::windows::fs::MetadataExt;
    [&dir, &worker, launcher]
        .into_iter()
        .all(|p| p.symlink_metadata().is_ok_and(|m| m.file_attributes() & 0x400 == 0))
}

fn foreground_matches(h: HWND, app: &App, activated: Option<u32>, display_spec: Option<&str>) -> bool {
    if h.0.is_null() || !input::in_scope_for(h, display_spec) {
        return false;
    }
    let class = probe::class_name(h);
    if is_shell_window_class(&class) {
        return false;
    }
    let pid = probe::owner_of(h).0;
    match app {
        App::Desktop(path) => probe::image_path(pid).is_some_and(|v| desktop_image(path, &v)),
        App::Packaged(id) => {
            activated.is_some()
                && (Some(pid) == activated || probe::package_app_id(pid).is_some_and(|s| s.eq_ignore_ascii_case(id)))
        }
        App::Folder(explorer) => {
            matches!(class.as_str(), "CabinetWClass" | "ExploreWClass")
                && probe::image_path(pid).is_some_and(|v| desktop_image(explorer, &v))
        }
    }
}

fn activation_window(matches: &[(isize, u32)], pid: u32, before: &[isize]) -> Option<isize> {
    // A second instance can coexist with an unrelated older document. Only
    // promote a unique activation PID, newly created window, or sole match.
    let mut exact = matches.iter().filter(|(_, owner)| *owner == pid);
    if let Some(&(h, _)) = exact.next() {
        if exact.next().is_none() {
            return Some(h);
        }
    }
    let mut new = matches.iter().filter(|(h, _)| !before.contains(h));
    if let Some(&(h, _)) = new.next() {
        return new.next().is_none().then_some(h);
    }
    if let [(h, _)] = matches { Some(*h) } else { None }
}

fn named_main(w: &crate::winlist::RawWindow, name: &str, path: &str) -> bool {
    let h = probe::hwnd(w.hwnd);
    if w.tool || w.cloaked || w.bounds[2] <= w.bounds[0] || w.bounds[3] <= w.bounds[1] {
        return false;
    }
    // SAFETY: read-only queries, never promote an owned popup or invisible helper.
    let required = (WS_CAPTION | WS_SYSMENU).0;
    if unsafe { GetAncestor(h, GA_ROOTOWNER) } != h
        || unsafe { GetWindowLongPtrW(h, GWL_STYLE) } as u32 & required != required
    {
        return false;
    }
    let title = probe::title(w.hwnd);
    title.eq_ignore_ascii_case(name)
        || Path::new(path)
            .file_stem()
            .and_then(|s| s.to_str())
            .is_some_and(|s| title.eq_ignore_ascii_case(s))
}

fn desktop_windows(path: &str) -> Vec<crate::winlist::RawWindow> {
    probe::raw_windows()
        .into_iter()
        .filter(|w| {
            !w.tool
                && !w.cloaked
                && !is_shell_window_class(&w.class)
                && probe::image_path(w.pid).is_some_and(|v| desktop_image(path, &v))
        })
        .collect()
}

fn explorer_folder_windows(explorer: &str) -> Vec<crate::winlist::RawWindow> {
    probe::raw_windows()
        .into_iter()
        .filter(|w| {
            w.visible
                && !w.tool
                && !w.cloaked
                && matches!(w.class.as_str(), "CabinetWClass" | "ExploreWClass")
                && probe::image_path(w.pid).is_some_and(|v| desktop_image(explorer, &v))
        })
        .collect()
}

// Only a unique, visible shell button on the selected monitor may wake an
// installed app. Never scan the desktop or retry an uncertain Invoke.
fn shell_button(name: &str, epoch: LaunchEpoch, display_spec: Option<&str>) -> Result<bool, String> {
    use windows::Win32::System::Com::CLSCTX_INPROC_SERVER;
    use windows::Win32::System::Variant::VARIANT;
    use windows::Win32::UI::Accessibility::{
        CUIAutomation, IUIAutomation, IUIAutomationInvokePattern, TreeScope_Descendants, UIA_ButtonControlTypeId,
        UIA_InvokePatternId, UIA_NamePropertyId,
    };
    let Some(root) = std::env::var_os("SystemRoot") else {
        return Ok(false);
    };
    let shell = Path::new(&root).join("explorer.exe");
    let trusted = |pid| probe::image_path(pid).is_some_and(|p| shell.to_string_lossy().eq_ignore_ascii_case(&p));
    // SAFETY: COM is initialized, all reads are restricted to Explorer's own taskbar.
    unsafe {
        let Ok(uia) = CoCreateInstance::<_, IUIAutomation>(&CUIAutomation, None, CLSCTX_INPROC_SERVER) else {
            return Ok(false);
        };
        let Ok(condition) = uia.CreatePropertyCondition(UIA_NamePropertyId, &VARIANT::from(name)) else {
            return Ok(false);
        };
        let mut found = None;
        for w in probe::raw_windows().into_iter().filter(|w| {
            w.visible
                && !w.cloaked
                && matches!(
                    w.class.as_str(),
                    "Shell_TrayWnd"
                        | "Shell_SecondaryTrayWnd"
                        | "NotifyIconOverflowWindow"
                        | "TopLevelWindowForOverflowXamlIsland"
                )
        }) {
            let h = probe::hwnd(w.hwnd);
            if !trusted(w.pid) || !input::in_scope_for(h, display_spec) {
                continue;
            }
            let Ok(items) = uia
                .ElementFromHandle(h)
                .and_then(|e| e.FindAll(TreeScope_Descendants, &condition))
            else {
                continue;
            };
            for i in 0..items.Length().unwrap_or_default() {
                let Ok(e) = items.GetElement(i) else { continue };
                if e.CurrentControlType().ok() != Some(UIA_ButtonControlTypeId)
                    || e.CurrentProcessId().ok() != Some(w.pid as i32)
                    || !e.CurrentIsEnabled().is_ok_and(|b| b.as_bool())
                    || !e.CurrentIsOffscreen().is_ok_and(|b| !b.as_bool())
                {
                    continue;
                }
                if found.is_some() {
                    return Err("ambiguous_app".into());
                }
                found = Some((h, w.pid, e));
            }
        }
        let Some((h, pid, e)) = found else { return Ok(false) };
        let Ok(pattern) = e.GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId) else {
            return Ok(false);
        };
        if !input::in_scope_for(h, display_spec)
            || probe::pid_of(h) != pid
            || !trusted(pid)
            || !e.CurrentName().is_ok_and(|n| n == name)
            || !e.CurrentIsOffscreen().is_ok_and(|b| !b.as_bool())
        {
            return Err("off_target_window".into());
        }
        check(epoch)?;
        super::interrupt::check()?;
        pattern.Invoke().map_err(|_| "focus_unverified".to_string())?;
        Ok(true)
    }
}

fn wake_from_shell(name: &str, epoch: LaunchEpoch, display_spec: Option<&str>) -> Result<bool, String> {
    let invoked = shell_button(name, epoch, display_spec)?;
    check(epoch)?;
    Ok(invoked)
}

const MAX_FOCUS_ATTEMPTS: u8 = 3;
const FG_RESPONSIVE_TIMEOUT_MS: u32 = 150;

struct ThreadAttachGuard(u32, u32);

impl Drop for ThreadAttachGuard {
    fn drop(&mut self) {
        // SAFETY: detaches the exact thread pair attached by `AttachThreadInput`.
        unsafe {
            let _ = AttachThreadInput(self.0, self.1, false);
        }
    }
}

fn request_focus_with(
    try_direct: impl FnOnce() -> bool,
    fg_kind: impl FnOnce() -> freefall_client_core::transient_focus::FocusOwnerKind,
    fg_responsive: impl FnOnce() -> bool,
    try_attached: impl FnOnce() -> bool,
) -> bool {
    if try_direct() {
        return true;
    }
    if fg_kind() == freefall_client_core::transient_focus::FocusOwnerKind::SecurityPrompt {
        return false;
    }
    if !fg_responsive() {
        return false;
    }
    try_attached()
}

fn request_focus(h: HWND) -> bool {
    // SAFETY: callers verified the matching HWND and checked the motion epoch.
    unsafe {
        if IsIconic(h).as_bool() {
            if super::interrupt::check().is_err() {
                return false;
            }
            let _ = ShowWindowAsync(h, SW_RESTORE);
        }
        if super::interrupt::check().is_err() {
            return false;
        }
        let fg = std::cell::Cell::new(HWND::default());
        let try_direct = || {
            let _ = SetForegroundWindow(h);
            let cur = GetForegroundWindow();
            if cur == h {
                return true;
            }
            fg.set(cur);
            false
        };
        let fg_responsive = || {
            let cur_fg = fg.get();
            if cur_fg.0.is_null() {
                return false;
            }
            let mut probe_result = 0usize;
            SendMessageTimeoutW(
                cur_fg,
                WM_NULL,
                WPARAM(0),
                LPARAM(0),
                SMTO_ABORTIFHUNG | SMTO_NORMAL,
                FG_RESPONSIVE_TIMEOUT_MS,
                Some(&mut probe_result),
            )
            .0 != 0
        };
        let try_attached = || {
            if super::interrupt::check().is_err() {
                return false;
            }
            let cur_fg = fg.get();
            let cur_tid = GetCurrentThreadId();
            let fg_tid = GetWindowThreadProcessId(cur_fg, None);
            if fg_tid == 0 || fg_tid == cur_tid {
                return false;
            }
            if !AttachThreadInput(cur_tid, fg_tid, true).as_bool() {
                return false;
            }
            let _guard = ThreadAttachGuard(cur_tid, fg_tid);
            let _ = BringWindowToTop(h);
            let _ = SetForegroundWindow(h);
            GetForegroundWindow() == h
        };
        request_focus_with(
            try_direct,
            super::desktop_guard::foreground_owner_kind,
            fg_responsive,
            try_attached,
        )
    }
}

pub(super) struct Activation {
    hwnd: isize,
    owner: u32,
    start: u64,
    app: App,
    activated: Option<u32>,
    display_spec: Option<String>,
}

impl Activation {
    pub(super) fn state(&self) -> &'static str {
        let h = probe::hwnd(self.hwnd);
        if probe::owner_of(h).0 != self.owner || probe::start_time(self.owner) != Some(self.start) {
            return "unknown";
        }
        // SAFETY: read-only queries. Revalidate the scoped app, including hosted UWP windows.
        unsafe {
            if IsIconic(h).as_bool() {
                "minimized"
            } else if !windows::Win32::UI::WindowsAndMessaging::IsWindowVisible(h).as_bool() {
                "hidden"
            } else if !foreground_matches(h, &self.app, self.activated, self.display_spec.as_deref()) {
                "unknown"
            } else if GetForegroundWindow() == h {
                "foreground"
            } else {
                "background"
            }
        }
    }
}

fn apply_transient_focus_policy(
    kind: freefall_client_core::transient_focus::FocusOwnerKind,
    base_wait: Duration,
    deadline: &mut Instant,
    extended_for_helper: &mut bool,
) -> Result<(), &'static str> {
    use freefall_client_core::transient_focus::{FocusOwnerKind, benign_helper_extension};
    match kind {
        FocusOwnerKind::SecurityPrompt => Err("focus_unverified"),
        FocusOwnerKind::BenignHelper if !*extended_for_helper && !base_wait.is_zero() => {
            *extended_for_helper = true;
            *deadline += benign_helper_extension(base_wait);
            Ok(())
        }
        FocusOwnerKind::BenignHelper | FocusOwnerKind::Application => Ok(()),
    }
}

fn build_sanitized_command(path: &str) -> Result<std::process::Command, String> {
    let mut cmd = std::process::Command::new(path);
    cmd.current_dir(Path::new(path).parent().ok_or("unsupported_app")?)
        .env_clear()
        .envs(std::env::vars_os().filter(|(k, _)| {
            matches!(
                k.to_string_lossy().to_ascii_uppercase().as_str(),
                "SYSTEMROOT"
                    | "WINDIR"
                    | "USERPROFILE"
                    | "LOCALAPPDATA"
                    | "APPDATA"
                    | "PROGRAMDATA"
                    | "PATH"
                    | "TEMP"
                    | "TMP"
                    | "USERNAME"
                    | "USERDOMAIN"
                    | "PROGRAMFILES"
                    | "PROGRAMFILES(X86)"
                    | "PUBLIC"
            )
        }))
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null());
    Ok(cmd)
}

fn spawn_desktop_exe_args(path: &str, args: &[&str], epoch: LaunchEpoch) -> Result<(), String> {
    if !app_catalog::is_local_exe(path) || !catalog::is_plain_local_file(path) {
        return Err("open_not_found".into());
    }
    super::desktop_guard::require_dispatch()?;
    check(epoch)?;
    // Start a verified local executable directly with strictly validated argv
    // (no shell, no ShellExecute), breaking away from StarDive's ChildJob.
    let mut cmd = build_sanitized_command(path)?;
    for arg in args {
        cmd.arg(arg);
    }
    super::interrupt::check()?;
    let child = super::spawn_breakaway(&mut cmd, 0).map_err(|_| "open_failed")?;
    // SAFETY: grants foreground permission solely to the newly spawned target PID.
    unsafe {
        let _ = AllowSetForegroundWindow(child.id());
    }
    Ok(())
}

fn spawn_explorer_folder(explorer: &str, folder_path: &str, epoch: LaunchEpoch) -> Result<(), String> {
    use std::os::windows::process::CommandExt;
    if !app_catalog::is_local_exe(explorer) || !catalog::is_plain_local_file(explorer) {
        return Err("open_unavailable".into());
    }
    let raw_arg = app_catalog::format_explorer_folder_arg(folder_path).ok_or_else(|| "open_not_found".to_string())?;
    super::desktop_guard::require_dispatch()?;
    check(epoch)?;
    let mut cmd = build_sanitized_command(explorer)?;
    // Pass explicitly quoted raw argument so commas in valid folder paths never split Explorer's parser.
    cmd.raw_arg(raw_arg);
    super::interrupt::check()?;
    let child = super::spawn_breakaway(&mut cmd, 0).map_err(|_| "open_failed")?;
    // SAFETY: grants foreground permission solely to the newly spawned target PID.
    unsafe {
        let _ = AllowSetForegroundWindow(child.id());
    }
    Ok(())
}

#[allow(clippy::too_many_arguments)]
fn wait_activation(
    app: App,
    epoch: LaunchEpoch,
    display_spec: Option<&str>,
    activated: Option<u32>,
    before: Vec<isize>,
    before_front: Option<isize>,
    mut focus_attempts: u8,
    spawned: bool,
    restored: Option<(u32, u64)>,
) -> Result<Option<Activation>, String> {
    let base_wait = OPEN_ACTIVATION_WAIT;
    let mut until = Instant::now() + base_wait;
    let mut extended_for_helper = false;
    let mut next_probe = Instant::now() + Duration::from_millis(300);
    let dispatched = |attempts: u8| attempts > 0 || spawned || activated.is_some() || restored.is_some();
    loop {
        if let Err(e) = check(epoch) {
            return if dispatched(focus_attempts) { Ok(None) } else { Err(e) };
        }
        // SAFETY: read-only query. No launch retry on timeout or focus refusal.
        let front = unsafe { GetForegroundWindow() };
        let front_raw = front.0 as isize;
        let folder_window_fresh =
            !matches!(app, App::Folder(_)) || !before.contains(&front_raw) || before_front != Some(front_raw);
        if foreground_matches(front, &app, activated, display_spec)
            && folder_window_fresh
            && restored.is_none_or(|(pid, start)| probe::pid_of(front) == pid && probe::start_time(pid) == Some(start))
            && unsafe { !IsIconic(front).as_bool() && GetForegroundWindow() == front }
        {
            if let Err(e) = check(epoch) {
                return if dispatched(focus_attempts) { Ok(None) } else { Err(e) };
            }
            let owner = probe::owner_of(front).0;
            return Ok(probe::start_time(owner).map(|start| Activation {
                hwnd: front_raw,
                owner,
                start,
                app,
                activated,
                display_spec: display_spec.map(str::to_owned),
            }));
        }
        // 1:1 with macOS PR #699 Executor.waitFrontmost + TransientFocusPolicy:
        // fail closed immediately on security prompts; grant one bounded extension
        // (min(base_wait, 250ms)) when an IME / text-input helper briefly holds focus.
        if let Err(e) = apply_transient_focus_policy(
            super::desktop_guard::foreground_owner_kind(),
            base_wait,
            &mut until,
            &mut extended_for_helper,
        ) {
            return if dispatched(focus_attempts) {
                Ok(None)
            } else {
                Err(e.to_owned())
            };
        }
        // A newly opened File Explorer folder window (`CabinetWClass`/`ExploreWClass`) may not
        // automatically steal focus; promote a newly created in-scope folder window, never Taskbar/Desktop.
        if let App::Folder(explorer) = &app
            && focus_attempts < MAX_FOCUS_ATTEMPTS
            && Instant::now() >= next_probe
        {
            next_probe = Instant::now() + Duration::from_millis(250);
            if let Some(w) = explorer_folder_windows(explorer).into_iter().find(|w| {
                !before.contains(&w.hwnd)
                    && is_explorer_folder_window(probe::hwnd(w.hwnd))
                    && foreground_matches(probe::hwnd(w.hwnd), &app, None, display_spec)
            }) {
                let h = probe::hwnd(w.hwnd);
                if let Err(e) = check(epoch) {
                    return if dispatched(focus_attempts) { Ok(None) } else { Err(e) };
                }
                focus_attempts = focus_attempts.saturating_add(1);
                let _ = request_focus(h);
            }
        }
        // A tray restore or launcher can produce a new HWND without taking focus.
        // Re-enumerate, never start a second instance or repeat an activation.
        if let App::Desktop(path) = &app
            && focus_attempts < MAX_FOCUS_ATTEMPTS
            && Instant::now() >= next_probe
        {
            next_probe = Instant::now() + Duration::from_millis(250);
            let windows = desktop_windows(path);
            if let Some(w) = windows
                .iter()
                .filter(|w| w.visible && foreground_matches(probe::hwnd(w.hwnd), &app, None, display_spec))
                .find(|w| restored.is_none_or(|(pid, start)| w.pid == pid && probe::start_time(pid) == Some(start)))
            {
                let h = probe::hwnd(w.hwnd);
                if let Err(e) = check(epoch) {
                    return if dispatched(focus_attempts) { Ok(None) } else { Err(e) };
                }
                focus_attempts = focus_attempts.saturating_add(1);
                let _ = request_focus(h);
            }
        }
        // Store apps can return a transient launch PID and reuse a hosted CoreWindow.
        // Focus verified in-scope match, never issue a second activation.
        if let Some(pid) = activated.filter(|_| focus_attempts < MAX_FOCUS_ATTEMPTS && Instant::now() >= next_probe) {
            next_probe = Instant::now() + Duration::from_millis(250);
            let candidates: Vec<_> = probe::raw_windows()
                .into_iter()
                .filter(|w| w.visible && !w.tool && !w.cloaked)
                .filter(|w| foreground_matches(probe::hwnd(w.hwnd), &app, activated, display_spec))
                .map(|w| (w.hwnd, probe::owner_of(probe::hwnd(w.hwnd)).0))
                .collect();
            let chosen = activation_window(&candidates, pid, &before).or_else(|| candidates.first().map(|(h, _)| *h));
            if let Some(raw) = chosen {
                let h = probe::hwnd(raw);
                if let Err(e) = check(epoch) {
                    return if dispatched(focus_attempts) { Ok(None) } else { Err(e) };
                }
                if foreground_matches(h, &app, activated, display_spec) {
                    focus_attempts = focus_attempts.saturating_add(1);
                    let _ = request_focus(h);
                }
            }
        }
        if Instant::now() >= until {
            // Fact-only reporting (R-OPEN-04/05, 1:1 with macOS performOpen): once an app
            // launch or activation request has been dispatched, report `Ok(None)` (`open_state == "unknown"`)
            // so the brain observes the screen and decides whether to wait or retry.
            if dispatched(focus_attempts) {
                return Ok(None);
            }
            return Err("open_failed".into());
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

pub(super) fn activate(
    name: &str,
    desktop: bool,
    display_spec: Option<&str>,
    last_opened_exe: Option<&str>,
) -> Result<ActivateOutcome, String> {
    if !desktop || display_spec.is_none() {
        return Err("off_target_window".into());
    }
    super::desktop_guard::require_dispatch()?;
    let (input, motion) = monitor::motion_epoch().ok_or("mode_unavailable: stopped")?;
    let epoch = LaunchEpoch {
        input,
        motion,
        cursor: current_cursor_pos(),
    };

    // 1. URLs (`http`, `https`, `mailto`): never fall through on refused/invalid schemes.
    match app_catalog::link_url(name) {
        Err(code) => return Err(code.into()),
        Ok(Some(link)) => match link.scheme {
            app_catalog::OpenLinkScheme::Http | app_catalog::OpenLinkScheme::Https => {
                let exe = last_opened_exe
                    .filter(|p| catalog::is_registered_browser_exe(p) && catalog::is_plain_local_file(p))
                    .map(str::to_string)
                    .or_else(|| {
                        catalog::default_browser_cached()
                            .map(|b| b.exe_path)
                            .filter(|p| !app_catalog::is_denied_handler_exe(p) && catalog::is_plain_local_file(p))
                    })
                    .ok_or_else(|| "open_unavailable".to_string())?;
                spawn_desktop_exe_args(&exe, &[link.url.as_str()], epoch)?;
                let activation = wait_activation(
                    App::Desktop(exe),
                    epoch,
                    display_spec,
                    None,
                    Vec::new(),
                    None,
                    0,
                    true,
                    None,
                )?;
                return Ok(ActivateOutcome {
                    activation,
                    last_browser_update: LastBrowserUpdate::Keep,
                    kind: OpenKind::Url,
                    opened_bundle: None,
                });
            }
            app_catalog::OpenLinkScheme::Mailto => {
                let mail = catalog::mailto_handler_command().ok_or_else(|| "open_unavailable".to_string())?;
                let mut args: Vec<&str> = mail.prefix_args.iter().map(String::as_str).collect();
                args.push(link.url.as_str());
                spawn_desktop_exe_args(&mail.exe_path, &args, epoch)?;
                let activation = wait_activation(
                    App::Desktop(mail.exe_path),
                    epoch,
                    display_spec,
                    None,
                    Vec::new(),
                    None,
                    0,
                    true,
                    None,
                )?;
                return Ok(ActivateOutcome {
                    activation,
                    last_browser_update: LastBrowserUpdate::Keep,
                    kind: OpenKind::Draft,
                    opened_bundle: None,
                });
            }
        },
        Ok(None) => {}
    }

    // 2. Well-known user folders & verified existing plain directories.
    let user_profile = std::env::var("USERPROFILE").unwrap_or_default();
    if let Some(folder_path) = app_catalog::resolve_folder(name, &user_profile, &is_plain_dir) {
        let root = std::env::var("SystemRoot").map_err(|_| "open_unavailable".to_string())?;
        let explorer = format!(r"{root}\explorer.exe");
        if !app_catalog::is_local_exe(&explorer) || !catalog::is_plain_local_file(&explorer) {
            return Err("open_unavailable".into());
        }
        let before: Vec<isize> = explorer_folder_windows(&explorer).into_iter().map(|w| w.hwnd).collect();
        // SAFETY: read-only foreground query to distinguish newly activated Explorer windows.
        let before_front = Some(unsafe { GetForegroundWindow() }.0 as isize);
        spawn_explorer_folder(&explorer, &folder_path, epoch)?;
        let activation = wait_activation(
            App::Folder(explorer),
            epoch,
            display_spec,
            None,
            before,
            before_front,
            0,
            true,
            None,
        )?;
        return Ok(ActivateOutcome {
            activation,
            last_browser_update: LastBrowserUpdate::Clear,
            kind: OpenKind::Folder,
            opened_bundle: None,
        });
    }

    // 3 & 4. Installed multi-ID catalog + visible running desktop window fallback.
    let app = find(name)?;
    check(epoch)?;
    let last_browser_update = match &app {
        App::Desktop(path) => LastBrowserUpdate::Set(path.clone()),
        App::Packaged(_) | App::Folder(_) => LastBrowserUpdate::Clear,
    };
    let mut activated = None;
    let mut before = Vec::new();
    let mut focus_attempts = 0u8;
    let mut spawned = false;
    let mut restored = None;
    match &app {
        App::Desktop(path) => {
            let windows = desktop_windows(path);
            let mut in_scope_hits = windows
                .iter()
                .filter(|w| w.visible && foreground_matches(probe::hwnd(w.hwnd), &app, None, display_spec));
            let mut any_visible = windows.iter().filter(|w| w.visible);
            let mut in_scope_hidden = windows.iter().filter(|w| {
                !w.visible
                    && named_main(w, name, path)
                    && input::on_selected_display_for(probe::hwnd(w.hwnd), None, display_spec)
                    && probe::pid_of(probe::hwnd(w.hwnd)) == w.pid
                    && probe::image_path(w.pid).is_some_and(|v| desktop_image(path, &v))
            });
            if let Some(w) = in_scope_hits.next() {
                let h = probe::hwnd(w.hwnd);
                check(epoch)?;
                focus_attempts = 1;
                // SAFETY: activate topmost Z-order visible window on the shared display (1:1 with macOS NSWorkspace).
                if unsafe { GetForegroundWindow() } != h || w.iconic {
                    let _ = request_focus(h);
                }
            } else if any_visible.next().is_some() {
                return Err("off_target_window".into());
            } else if let Some(w) = in_scope_hidden.next() {
                let h = probe::hwnd(w.hwnd);
                let start = probe::start_time(w.pid).ok_or("off_target_window")?;
                check(epoch)?;
                // SAFETY: catalog-matched main window on the selected monitor.
                super::interrupt::check()?;
                if !unsafe { ShowWindowAsync(h, if w.iconic { SW_RESTORE } else { SW_SHOW }) }.as_bool() {
                    return Err("open_failed".into());
                }
                restored = Some((w.pid, start));
            } else if !crate::catalog::is_default_browser_query(name)
                && !is_default_browser_path(path)
                && windows
                    .iter()
                    .any(|w| !w.visible && input::on_selected_display_for(probe::hwnd(w.hwnd), None, display_spec))
                && wake_from_shell(name, epoch, display_spec)?
            {
                spawned = true;
            } else {
                spawn_desktop_exe_args(path, &[], epoch)?;
                spawned = true;
            }
        }
        App::Packaged(id) => {
            before = probe::raw_windows().into_iter().map(|w| w.hwnd).collect();
            // SAFETY: activate only the catalog-provided package ID, without arguments.
            unsafe {
                let manager: IApplicationActivationManager =
                    CoCreateInstance(&ApplicationActivationManager, None, CLSCTX_LOCAL_SERVER)
                        .map_err(|_| "unsupported_app")?;
                super::desktop_guard::require_dispatch()?;
                check(epoch)?;
                super::interrupt::check()?;
                activated = Some(
                    manager
                        .ActivateApplication(&HSTRING::from(id.as_str()), PCWSTR::null(), AO_NONE)
                        .map_err(|_| "open_failed")?,
                );
            }
        }
        App::Folder(_) => unreachable!("find() only returns Desktop or Packaged"),
    }
    let fallback_bundle = opened_bundle_for_app(&app);
    let activation = wait_activation(
        app,
        epoch,
        display_spec,
        activated,
        before,
        None,
        focus_attempts,
        spawned,
        restored,
    )?;
    let opened_bundle = activation
        .as_ref()
        .and_then(|a| probe::package_app_id(a.owner))
        .map(|s| s.trim().to_owned())
        .filter(|s| !s.is_empty() && s.len() <= 255)
        .or(fallback_bundle);
    Ok(ActivateOutcome {
        activation,
        last_browser_update,
        kind: OpenKind::App,
        opened_bundle,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    #[ignore = "restore one already running desktop application on the selected display, no input or capture"]
    fn restore_running_app() {
        let _com = super::super::init().unwrap();
        let _monitor = monitor::Monitor::start().unwrap();
        let name = std::env::var("STARDIVE_TEST_RUNNING_APP").unwrap();
        let app = find(&name).unwrap();
        let App::Desktop(path) = &app else { panic!() };
        let windows = desktop_windows(path);
        let matches: Vec<_> = windows.iter().filter(|w| named_main(w, &name, path)).collect();
        let [main] = matches.as_slice() else {
            panic!("expected one named top-level window")
        };
        let pid = main.pid;
        let binding = probe::start_time(pid).unwrap();
        eprintln!("original visible={} minimized={}", main.visible, main.iconic);
        let start = Instant::now();
        let env_display = std::env::var("STARDIVE_DISPLAY").ok();
        let status = activate(&name, true, env_display.as_deref(), None).map(|_| ());
        std::thread::sleep(Duration::from_millis(160));
        // SAFETY: read-only verification of the actual foreground process.
        let front = unsafe { GetForegroundWindow() };
        let visible = desktop_windows(path)
            .into_iter()
            .any(|w| w.visible && !w.iconic && w.pid == pid && named_main(&w, &name, path));
        eprintln!(
            "elapsed_ms={} visible={} front_match={} status={status:?}",
            start.elapsed().as_millis(),
            visible,
            probe::pid_of(front) == pid
        );
        status.unwrap();
        assert!(visible && foreground_matches(front, &app, None, env_display.as_deref()));
        assert_eq!(probe::pid_of(front), pid);
        assert_eq!(probe::start_time(pid), Some(binding));
    }
    #[test]
    fn launcher_requires_the_exact_installed_pair() {
        let base = std::env::temp_dir().join(format!("StarDiveLaunch{}", std::process::id()));
        std::fs::create_dir(&base).unwrap();
        let app = base.join("app");
        let stub = base.join("example.exe");
        let exe = app.join("example.exe");
        let matches = || super::desktop_image(stub.to_str().unwrap(), exe.to_str().unwrap());
        assert!(!matches());
        std::fs::create_dir(&app).unwrap();
        std::fs::write(&stub, []).unwrap();
        assert!(!matches());
        std::fs::write(&exe, []).unwrap();
        assert!(matches());
        assert!(!super::desktop_image(stub.to_str().unwrap(), r"C:\other\example.exe"));
        std::fs::remove_file(&stub).unwrap();
        std::fs::remove_file(&exe).unwrap();
        std::fs::remove_dir(&app).unwrap();
        std::fs::remove_dir(&base).unwrap();
    }

    #[test]
    fn activation_identity_or_unique_window_only() {
        let hits = [(1, 10), (2, 20)];
        assert_eq!(activation_window(&hits, 20, &[1, 2]), Some(2));
        assert_eq!(activation_window(&hits, 30, &[1]), Some(2));
        assert_eq!(activation_window(&hits, 30, &[1, 2]), None);
        assert_eq!(activation_window(&hits, 30, &[]), None);
        assert_eq!(activation_window(&[(1, 10), (2, 10)], 10, &[1, 2]), None);
    }
    #[test]
    fn launch_tolerates_tiny_mouse_jitter_but_stops_on_real_move() {
        assert!(launch_motion_allowed(Some((100, 100)), Some((100, 100))));
        assert!(launch_motion_allowed(Some((100, 100)), Some((103, 98))));
        assert!(launch_motion_allowed(Some((100, 100)), Some((124, 100))));
        assert!(!launch_motion_allowed(Some((100, 100)), Some((125, 100))));
        assert!(!launch_motion_allowed(Some((100, 100)), Some((120, 120))));
        assert!(!launch_motion_allowed(None, Some((100, 100))));
        assert!(!launch_motion_allowed(Some((100, 100)), None));
    }

    #[test]
    fn reject_paths_urls_switches_and_remote_targets() {
        for n in [
            "",
            "   ",
            "file:///abc",
            "a/b",
            r"C:\App.exe",
            "a\nb",
            "--flag",
            " --flag ",
            "a|b",
        ] {
            assert!(!valid_name(n));
        }
        assert!(valid_name("应用 A"));
        assert!(valid_name(" Notepad "));
        assert!(local_exe(r"C:\Program Files\App\App.exe"));
        for p in [
            r"\\host\share\App.exe",
            r"C:\app.exe -arg",
            r"C:\app.lnk",
            r"C:\a.exe:b.exe",
        ] {
            assert!(!local_exe(p));
        }
        assert!(benign_shortcut_args(""));
        assert!(benign_shortcut_args("   "));
        assert!(benign_shortcut_args("--source-shortcut-location=start-menu"));
        assert!(benign_shortcut_args("--SOURCE-SHORTCUT-LOCATION=Start-Menu"));
        assert!(benign_shortcut_args("--launch-from=startmenu"));
        assert!(benign_shortcut_args("/from=startmenu"));
        for bad in [
            "/c calc.exe",
            "/k cmd",
            "--app=https://example.com",
            "--profile-directory=Default",
            "--source-shortcut-location=start-menu --incognito",
            "/x {1234}",
            "-removeonly",
        ] {
            assert!(!benign_shortcut_args(bad), "should reject: {bad}");
        }
    }
    #[test]
    fn transient_focus_policy_aborts_on_security_prompt_and_extends_once_for_benign_helper() {
        use freefall_client_core::transient_focus::FocusOwnerKind;
        let base_wait = Duration::from_secs(3);
        let start = Instant::now();
        let mut deadline = start + base_wait;
        let mut extended = false;

        // Ordinary app leaves deadline untouched.
        assert_eq!(
            apply_transient_focus_policy(FocusOwnerKind::Application, base_wait, &mut deadline, &mut extended),
            Ok(())
        );
        assert_eq!(deadline, start + base_wait);
        assert!(!extended);

        // Benign helper extends once by min(base_wait, 250ms).
        assert_eq!(
            apply_transient_focus_policy(FocusOwnerKind::BenignHelper, base_wait, &mut deadline, &mut extended),
            Ok(())
        );
        assert_eq!(deadline, start + base_wait + Duration::from_millis(250));
        assert!(extended);

        // Repeated helper samples never extend a second time.
        assert_eq!(
            apply_transient_focus_policy(FocusOwnerKind::BenignHelper, base_wait, &mut deadline, &mut extended),
            Ok(())
        );
        assert_eq!(deadline, start + base_wait + Duration::from_millis(250));

        // Security prompt aborts immediately.
        assert_eq!(
            apply_transient_focus_policy(FocusOwnerKind::SecurityPrompt, base_wait, &mut deadline, &mut extended),
            Err("focus_unverified")
        );
    }

    #[test]
    fn open_activation_wait_is_unified_five_seconds() {
        assert_eq!(OPEN_ACTIVATION_WAIT, Duration::from_secs(5));
    }

    #[test]
    fn request_focus_direct_success_skips_thread_attach_fallback() {
        use freefall_client_core::transient_focus::FocusOwnerKind;
        let mut attach_called = false;
        let ok = request_focus_with(
            || true,
            || FocusOwnerKind::Application,
            || true,
            || {
                attach_called = true;
                true
            },
        );
        assert!(ok);
        assert!(!attach_called);
    }

    #[test]
    fn request_focus_uses_attached_fallback_when_foreground_locked() {
        use freefall_client_core::transient_focus::FocusOwnerKind;
        let mut attach_called = false;
        let ok = request_focus_with(
            || false,
            || FocusOwnerKind::Application,
            || true,
            || {
                attach_called = true;
                true
            },
        );
        assert!(ok);
        assert!(attach_called);
    }

    #[test]
    fn request_focus_skips_attach_for_security_prompt_or_unresponsive_foreground() {
        use freefall_client_core::transient_focus::FocusOwnerKind;
        let mut attach_called = false;
        assert!(!request_focus_with(
            || false,
            || FocusOwnerKind::SecurityPrompt,
            || true,
            || {
                attach_called = true;
                true
            },
        ));
        assert!(!attach_called);

        assert!(!request_focus_with(
            || false,
            || FocusOwnerKind::Application,
            || false,
            || {
                attach_called = true;
                true
            },
        ));
        assert!(!attach_called);
    }

    #[test]
    fn open_focus_retries_are_bounded_to_three_attempts() {
        assert_eq!(MAX_FOCUS_ATTEMPTS, 3);
    }

    #[test]
    fn opened_bundle_for_app_matches_probe_frontmost_bundle_format() {
        assert_eq!(
            opened_bundle_for_app(&App::Desktop(
                r"C:\Program Files\Google\Chrome\Application\Chrome.exe".into()
            )),
            Some("chrome.exe".into())
        );
        assert_eq!(
            opened_bundle_for_app(&App::Desktop(
                r"C:\Program Files\Microsoft Office\root\Office16\WINWORD.EXE".into()
            )),
            Some("winword.exe".into())
        );
        assert_eq!(
            opened_bundle_for_app(&App::Packaged("Microsoft.WindowsCalculator_8wekyb3d8bbwe!App".into())),
            Some("Microsoft.WindowsCalculator_8wekyb3d8bbwe!App".into())
        );
        assert_eq!(
            opened_bundle_for_app(&App::Folder(r"C:\Windows\explorer.exe".into())),
            None
        );
    }

    #[test]
    #[ignore = "read-only catalog check on a Windows desktop"]
    fn catalog_only() {
        let _com = super::super::init().unwrap();
        for name in ["飞书", "计算器"] {
            assert!(find(name).is_ok(), "{name}");
        }
        assert!(find("StarDive nonexistent test 56718").is_err());
    }
}
