//! Resident local StarDive Python Brain process manager for Windows Tauri.
//!
//! Mirrors macOS `BrainProcess.swift` lifecycle management and `clients/windows/src/brain.rs`
//! port/probe policy:
//! - Maintains a single resident local Python Brain child process across tasks and live calls.
//! - Preserves PR #241 Ed25519-signed pure-Python hot-updates by booting via `brain/boot.py`
//!   when present.
//! - Launches through the registered `stardive serve` console entry point (keeping the
//!   internal `src/freefall/` Python package path intact for hotfix compatibility while
//!   identifying externally as StarDive).
//! - Tracks launch configuration fingerprints (`provider_spec`, `base_url`, `edition`,
//!   `hotfix_version`, extra args/env, key digest) and gracefully restarts only when the
//!   fingerprint changes or after applying a hotfix.
//! - Generates a 32-byte OS CSPRNG `FREEFALL_OWNER_TOKEN`, probes existing listeners via
//!   `/v1/freefall-probe` (expecting WebSocket Close `1008 "expected /v1/session"`), and
//!   shifts up to 10 subsequent ports when a non-StarDive program occupies the requested port.
//! - Sets `FREEFALL_EXIT_WITH_APP=1` and retains the child's `stdin` write handle so normal
//!   shutdown or host crash delivers EOF immediately and leaves zero orphan processes.

#![allow(dead_code)]

use std::collections::{BTreeMap, VecDeque};
use std::fs::{File, OpenOptions};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{IpAddr, Ipv4Addr, SocketAddr, TcpStream};
use std::os::windows::fs::MetadataExt;
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, Once};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use freefall_client_core::owner as core_owner;

/// Production per-user profile folder name under `%LOCALAPPDATA%`.
pub const SERVICE_APP_DIR: &str = "StarDive";
/// Legacy test-era profile folder name automatically migrated on startup.
pub const LEGACY_SERVICE_APP_DIR: &str = "StarDiveIslandTest007";
/// Production WebView2 user-data folder name matching `tauri.conf.json` `identifier`.
pub const WEBVIEW_PROFILE_DIR: &str = "com.starixs.stardive";
/// Legacy test-era WebView2 user-data folder migrated before Tauri initializes WebView2.
pub const LEGACY_WEBVIEW_PROFILE_DIR: &str = "com.starixs.stardive.tauri007";
/// One-time completion sentinel written inside `%LOCALAPPDATA%\StarDive\Service` so a
/// fallback merge never re-runs and resurrects files later deleted by the user (logout,
/// voiceprint deletion, key removal, memory clear).
const LEGACY_PROFILE_MIGRATED_MARKER: &str = ".legacy-profile-migrated";

/// Default loopback port for the local StarDive Brain WebSocket endpoint.
pub const DEFAULT_PORT: u16 = 8765;
/// Maximum consecutive ports tried after `requested_port` when occupied by another program.
pub const FALLBACK_PORTS: u16 = 10;
/// Environment variable through which legacy callers passed the owner token.
/// Resident launches deliver secrets over stdin (`SECRETS_STDIN_ENV=1`).
pub const OWNER_TOKEN_ENV: &str = "FREEFALL_OWNER_TOKEN";
/// Environment variable instructing the Brain to read a single-line JSON secret
/// payload from stdin before watching stdin EOF for parent exit.
pub const SECRETS_STDIN_ENV: &str = "FREEFALL_SECRETS_STDIN";
/// Environment variable instructing the Brain to exit immediately on stdin EOF.
pub const EXIT_WITH_APP_ENV: &str = "FREEFALL_EXIT_WITH_APP";
/// Optional non-secret opt-in enabling Qwen native voice output (`STARDIVE_QWEN_NATIVE_AUDIO=1`).
pub const QWEN_NATIVE_AUDIO_ENV: &str = "STARDIVE_QWEN_NATIVE_AUDIO";
const VOICE_OPT_IN_FILE: &str = "voice-ab.env";

fn parse_env_bool(raw: &str) -> Option<bool> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "1" | "true" | "yes" | "on" => Some(true),
        "0" | "false" | "no" | "off" => Some(false),
        _ => None,
    }
}

/// Read whitelisted non-secret voice opt-in flags from an optional local `<root_dir>/voice-ab.env`.
/// Refuses symlinks/reparse points and ignores any non-whitelisted or secret keys.
pub(crate) fn load_voice_opt_in_env(root_dir: &Path) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    let path = root_dir.join(VOICE_OPT_IN_FILE);
    let Ok(meta) = std::fs::symlink_metadata(&path) else {
        return out;
    };
    if meta.file_type().is_symlink() || (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0 || !meta.is_file()
    {
        return out;
    }
    if meta.len() > 8 * 1024 {
        return out;
    }
    let Ok(raw) = std::fs::read_to_string(&path) else {
        return out;
    };
    for line in raw.trim_start_matches('\u{feff}').lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let Some((k, v)) = trimmed.split_once('=') else {
            continue;
        };
        let key = k.trim();
        let val = v.trim();
        if key.eq_ignore_ascii_case(QWEN_NATIVE_AUDIO_ENV)
            && let Some(enabled) = parse_env_bool(val)
        {
            out.insert(
                QWEN_NATIVE_AUDIO_ENV.to_string(),
                if enabled { "1" } else { "0" }.to_string(),
            );
        }
    }
    out
}

/// Whether Qwen native voice output is supported by this desktop runtime (controlled per-call by the user's switch).
/// Enabled by default unless explicitly set to `0`/`false`/`no`/`off` via process env or `<exe_dir>/voice-ab.env`.
pub(crate) fn qwen_native_audio_enabled() -> bool {
    if let Ok(v) = std::env::var(QWEN_NATIVE_AUDIO_ENV)
        && let Some(enabled) = parse_env_bool(&v)
    {
        return enabled;
    }
    let Ok(exe) = std::env::current_exe() else {
        return true;
    };
    let Some(root) = exe.parent() else {
        return true;
    };
    load_voice_opt_in_env(root)
        .get(QWEN_NATIVE_AUDIO_ENV)
        .and_then(|v| parse_env_bool(v))
        .unwrap_or(true)
}

const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
const PROBE_CONNECT_TIMEOUT: Duration = Duration::from_millis(300);
const PROBE_TOTAL_TIMEOUT: Duration = Duration::from_secs(1);
const DEFAULT_START_TIMEOUT: Duration = Duration::from_secs(30);
const DEFAULT_GRACEFUL_STOP_TIMEOUT: Duration = Duration::from_secs(3);
const KEEP_LOG_LINES: usize = 200;
const BRAIN_LOG_MAX_BYTES: u64 = 4 * 1024 * 1024;
const BRAIN_LOG_BACKUPS: u8 = 2;
const MAX_LOG_LINE_BYTES: usize = 16 * 1024;
const MAX_ACTIVE_JSON_BYTES: u64 = 64 * 1024;
const MAX_HOTFIX_FAILURES: i64 = 2;

fn is_raixis_vendor(vendor: &str) -> bool {
    let v = vendor.trim();
    v.eq_ignore_ascii_case("raixis") || v.eq_ignore_ascii_case("raixis-realtime")
}

/// Fallback Python one-liner when `brain/boot.py` and `stardive.exe` are absent,
/// still entering through the `stardive` `console_scripts` entry point from `pyproject.toml`.
const STARDIVE_CONSOLE_SHIM: &str = "import importlib.metadata as m, sys; \
eps = m.entry_points(group='console_scripts', name='stardive'); \
fn = next(iter(eps)).load() if eps else __import__('freefall.cli', fromlist=['main']).main; \
sys.argv = ['stardive', *sys.argv[1:]]; \
raise SystemExit(fn() or 0)";

/// Configuration fingerprint identifying a resident StarDive Brain launch.
///
/// Identical fingerprints reuse the running Brain PID; any change triggers a
/// graceful restart.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BrainFingerprint {
    /// Local loopback host (`"127.0.0.1"`, `"localhost"` -> `"127.0.0.1"`, or `"::1"`).
    pub host: String,
    /// Preferred loopback port (defaults to [`DEFAULT_PORT`]).
    pub port: u16,
    /// Provider spec (e.g. `"raixis:doubao-seed-2-2-turbo"`, `"ollama:qwen3-vl:4b-instruct"`).
    pub provider_spec: String,
    /// Optional custom provider base URL (ignored for official builds and `raixis:*`).
    pub base_url: Option<String>,
    /// Build edition (`"official"` or `"opensource"`).
    pub edition: String,
    /// Active PR #241 hotfix version (automatically detected from `active.json` when `None`).
    pub hotfix_version: Option<String>,
    /// Extra CLI arguments appended to `stardive serve`.
    pub extra_args: Vec<String>,
    /// Non-secret digest of in-memory provider API keys so rotating keys restarts the Brain.
    pub keys_digest: Option<String>,
    /// Non-secret extra environment variables for the Brain child process.
    pub extra_env: BTreeMap<String, String>,
}

impl BrainFingerprint {
    /// Text requests have no audio settings. They may reuse a live Brain, but
    /// the next call must still match its own device and speaker mode exactly.
    pub(crate) fn can_serve(&self, requested: &Self) -> bool {
        if self == requested {
            return true;
        }
        if requested.extra_env.contains_key("STARDIVE_WINDOWS_MIC")
            || requested.extra_env.contains_key("STARDIVE_SPEAKER")
            || !self.extra_env.contains_key("STARDIVE_WINDOWS_MIC")
        {
            return false;
        }
        let mut text = self.clone();
        text.extra_env.remove("STARDIVE_WINDOWS_MIC");
        text.extra_env.remove("STARDIVE_SPEAKER");
        &text == requested
    }

    pub fn new(provider_spec: impl Into<String>, official: bool) -> Self {
        Self {
            host: "127.0.0.1".into(),
            port: DEFAULT_PORT,
            provider_spec: provider_spec.into(),
            base_url: None,
            edition: if official {
                "official".into()
            } else {
                "opensource".into()
            },
            hotfix_version: None,
            extra_args: Vec::new(),
            keys_digest: None,
            extra_env: BTreeMap::new(),
        }
    }

    fn normalized(
        &self,
        forced_official: bool,
        detected_hotfix: Option<String>,
        keys: &BTreeMap<String, String>,
    ) -> Result<(Self, IpAddr), String> {
        let ip = parse_loopback_host(&self.host)?;
        let is_official = forced_official || self.edition.trim().eq_ignore_ascii_case("official");
        let provider_spec = self.provider_spec.trim().to_string();
        let is_raixis = is_raixis_vendor(provider_spec.split(':').next().unwrap_or(""));
        let base_url = if is_official || is_raixis {
            None
        } else {
            self.base_url
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
        };
        let keys_digest = if is_official || is_raixis {
            None
        } else if self.keys_digest.is_some() {
            self.keys_digest.clone()
        } else {
            keys_fingerprint(keys)
        };
        let hotfix_version = self
            .hotfix_version
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .or(detected_hotfix);
        let mut clean_env = BTreeMap::new();
        for (k, v) in &self.extra_env {
            let key = k.trim();
            let val = v.trim();
            if key.is_empty() || val.is_empty() || is_blocked_extra_env(key, is_official) {
                continue;
            }
            clean_env.insert(key.to_string(), val.to_string());
        }
        Ok((
            Self {
                host: ip.to_string(),
                port: self.port,
                provider_spec,
                base_url,
                edition: if is_official {
                    "official".into()
                } else {
                    "opensource".into()
                },
                hotfix_version,
                extra_args: self.extra_args.clone(),
                keys_digest,
                extra_env: clean_env,
            },
            ip,
        ))
    }
}

/// Stable local WebSocket endpoint for the resident StarDive Brain.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BrainEndpoint {
    /// Literal loopback WebSocket URL (e.g. `"ws://127.0.0.1:8765/v1/session"`).
    pub ws_url: String,
    /// 64-character lowercase hex owner token (`FREEFALL_OWNER_TOKEN`).
    pub owner_token: String,
    /// Resident child process ID.
    pub pid: u32,
    /// Literal loopback bind host (`"127.0.0.1"` or `"::1"`).
    pub host: String,
    /// Actual listening port.
    pub port: u16,
    /// Originally requested port before any conflict shift.
    pub requested_port: u16,
    /// Plain StarDive note when a non-StarDive program held `requested_port`.
    pub moved_note: Option<String>,
}

/// Result of probing a candidate loopback TCP address.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PortListener {
    /// Nobody listens and the port is locally bindable.
    Nothing,
    /// A StarDive Brain answered `/v1/freefall-probe` with WS Close `1008 "expected /v1/session"`.
    StarDive,
    /// Another non-StarDive program accepted the connection.
    Other,
    /// Nothing answered and binding failed (Windows reserved port exclusion range).
    Reserved,
}

/// Outcome of migrating the legacy `%LOCALAPPDATA%\StarDiveIslandTest007\Service` profile
/// to `%LOCALAPPDATA%\StarDive\Service`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ProfileMigration {
    /// Fresh install or already migrated.
    NotNeeded,
    /// Atomically renamed legacy `Service` directory into `StarDive\Service`.
    Renamed,
    /// Both directories existed; copied missing regular files from legacy without clobbering target.
    Merged { copied: usize },
    /// Refused because a path component is a symlink/reparse point or I/O failed safely.
    SkippedUnsafe,
}

fn copy_missing_tree(src: &Path, dst: &Path) -> usize {
    if is_symlink_or_reparse(src) || is_symlink_or_reparse(dst) {
        return 0;
    }
    let Ok(entries) = std::fs::read_dir(src) else {
        return 0;
    };
    let mut copied = 0usize;
    for entry in entries.flatten() {
        let from = entry.path();
        if is_symlink_or_reparse(&from) {
            continue;
        }
        let Ok(meta) = std::fs::symlink_metadata(&from) else {
            continue;
        };
        let to = dst.join(entry.file_name());
        if is_symlink_or_reparse(&to) {
            continue;
        }
        if meta.is_dir() {
            if std::fs::create_dir_all(&to).is_ok() {
                copied += copy_missing_tree(&from, &to);
            }
        } else if meta.is_file() && !to.exists() && std::fs::copy(&from, &to).is_ok() {
            copied += 1;
        }
    }
    copied
}

/// Losslessly migrate `%LOCALAPPDATA%\StarDiveIslandTest007\Service` to `%LOCALAPPDATA%\StarDive\Service`.
///
/// Windows DPAPI blobs (keys, Raixis auth, memory, voiceprint) are bound to the Windows user SID
/// rather than the directory path, so moving/copying preserves all encrypted user state intact.
pub fn migrate_legacy_profile(local_app_data: &Path) -> ProfileMigration {
    if is_symlink_or_reparse(local_app_data) {
        return ProfileMigration::SkippedUnsafe;
    }
    let legacy_parent = local_app_data.join(LEGACY_SERVICE_APP_DIR);
    let legacy_service = legacy_parent.join("Service");
    let target_parent = local_app_data.join(SERVICE_APP_DIR);
    let target_service = target_parent.join("Service");
    let marker = target_service.join(LEGACY_PROFILE_MIGRATED_MARKER);

    for path in [
        &legacy_parent,
        &legacy_service,
        &target_parent,
        &target_service,
        &marker,
    ] {
        if is_symlink_or_reparse(path) {
            return ProfileMigration::SkippedUnsafe;
        }
    }
    if marker.exists() || !legacy_service.is_dir() {
        return ProfileMigration::NotNeeded;
    }
    if !target_service.exists() {
        if std::fs::create_dir_all(&target_parent).is_err() {
            return ProfileMigration::SkippedUnsafe;
        }
        if std::fs::rename(&legacy_service, &target_service).is_ok() {
            let _ = std::fs::remove_dir(&legacy_parent);
            if !is_symlink_or_reparse(&marker) {
                let _ = std::fs::write(&marker, b"1\n");
            }
            return ProfileMigration::Renamed;
        }
        // Cross-volume or busy fallback: copy non-destructively into target.
        if std::fs::create_dir_all(&target_service).is_err() {
            return ProfileMigration::SkippedUnsafe;
        }
        let copied = copy_missing_tree(&legacy_service, &target_service);
        if !is_symlink_or_reparse(&marker) {
            let _ = std::fs::write(&marker, b"1\n");
        }
        return ProfileMigration::Merged { copied };
    }
    if !target_service.is_dir() {
        return ProfileMigration::SkippedUnsafe;
    }
    let copied = copy_missing_tree(&legacy_service, &target_service);
    if !is_symlink_or_reparse(&marker) {
        let _ = std::fs::write(&marker, b"1\n");
    }
    ProfileMigration::Merged { copied }
}

/// Losslessly rename legacy `%LOCALAPPDATA%\com.starixs.stardive.tauri007` WebView2 user-data
/// directory to `%LOCALAPPDATA%\com.starixs.stardive` before Tauri initializes WebView2 so
/// upgrading users keep `localStorage` preferences, shortcuts, and onboarding state.
pub fn migrate_legacy_webview_profile(local_app_data: &Path) -> ProfileMigration {
    if is_symlink_or_reparse(local_app_data) {
        return ProfileMigration::SkippedUnsafe;
    }
    let legacy = local_app_data.join(LEGACY_WEBVIEW_PROFILE_DIR);
    let target = local_app_data.join(WEBVIEW_PROFILE_DIR);
    if is_symlink_or_reparse(&legacy) || is_symlink_or_reparse(&target) {
        return ProfileMigration::SkippedUnsafe;
    }
    if !legacy.is_dir() || target.exists() {
        return ProfileMigration::NotNeeded;
    }
    match std::fs::rename(&legacy, &target) {
        Ok(()) => ProfileMigration::Renamed,
        Err(_) => ProfileMigration::SkippedUnsafe,
    }
}

static PROFILE_MIGRATION_ONCE: Once = Once::new();

/// Resolve `%LOCALAPPDATA%\StarDive\Service`, running one-time lossless migration from
/// `%LOCALAPPDATA%\StarDiveIslandTest007\Service` on the first call.
pub fn default_service_home_dir() -> Option<PathBuf> {
    let local_app_data = PathBuf::from(std::env::var_os("LOCALAPPDATA")?);
    PROFILE_MIGRATION_ONCE.call_once(|| {
        let _ = migrate_legacy_profile(&local_app_data);
    });
    Some(local_app_data.join(SERVICE_APP_DIR).join("Service"))
}

/// Filesystem locations used by [`BrainManager`].
#[derive(Debug, Clone)]
pub struct BrainRuntimePaths {
    /// Desktop installation root (parent of `StarDiveDesktop.exe`, `brain/`, `desktop.toml`).
    pub root_dir: PathBuf,
    /// Service profile directory (`%LOCALAPPDATA%\StarDive\Service`).
    pub service_home: PathBuf,
    /// PR #241 brain hotfix root (`<service_home>\.stardive\brain-patches`).
    pub patch_root: PathBuf,
    /// Log directory (`<service_home>\.stardive\logs`).
    pub log_dir: PathBuf,
}

impl BrainRuntimePaths {
    pub fn discover_desktop() -> Result<Self, String> {
        let exe = std::env::current_exe().map_err(|_| "无法定位 StarDive 客户端目录".to_string())?;
        let root_dir = exe
            .parent()
            .ok_or_else(|| "无法定位 StarDive 安装目录".to_string())?
            .to_path_buf();
        let service_home = default_service_home_dir().ok_or_else(|| "无法确定本机用户数据目录".to_string())?;
        Ok(Self::from_roots(root_dir, service_home))
    }

    pub fn from_roots(root_dir: PathBuf, service_home: PathBuf) -> Self {
        let stardive_dir = service_home.join(".stardive");
        Self {
            root_dir,
            service_home,
            patch_root: stardive_dir.join("brain-patches"),
            log_dir: stardive_dir.join("logs"),
        }
    }
}

/// Resolved command-line plan for spawning the local StarDive Brain.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LaunchPlan {
    pub program: PathBuf,
    pub args: Vec<String>,
    pub used_boot: bool,
    pub current_dir: Option<PathBuf>,
}

/// Port chosen for launching our owned Brain.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SelectedPort {
    pub addr: SocketAddr,
    pub moved_note: Option<String>,
}

type ProbeFn = Arc<dyn Fn(SocketAddr, Duration) -> PortListener + Send + Sync>;
type ChildAssignHook = Arc<dyn Fn(&Child) + Send + Sync>;
type CommandHook = Arc<
    dyn Fn(
            &BrainRuntimePaths,
            SocketAddr,
            &BrainFingerprint,
            &str,
            &BTreeMap<String, String>,
            bool,
        ) -> Result<Command, String>
        + Send
        + Sync,
>;

struct RunningBrain {
    child: Child,
    // The app-wide job stays alive across restarts. Keep a separate lifetime
    // for descendants of this Brain that inherited its stdout/stderr handles.
    process_tree: Option<crate::ChildJob>,
    /// Kept open for the entire lifetime of the Brain. Dropping this write end
    /// triggers EOF on the child's stdin (`FREEFALL_EXIT_WITH_APP=1`).
    stdin: Option<ChildStdin>,
    endpoint: BrainEndpoint,
    addr: SocketAddr,
    fingerprint: BrainFingerprint,
    output_tail: Arc<Mutex<VecDeque<String>>>,
    readers: Vec<JoinHandle<()>>,
}

struct ManagerInner {
    running: Option<RunningBrain>,
    last_launch: Option<(BrainFingerprint, BTreeMap<String, String>)>,
    hotfix_epoch: u64,
    active_hotfix_epoch: u64,
}

/// Tauri Managed State owning the single resident StarDive Python Brain child process.
pub struct BrainManager {
    official: bool,
    paths_override: Option<BrainRuntimePaths>,
    start_timeout: Duration,
    graceful_stop_timeout: Duration,
    probe_timeout: Duration,
    fallback_ports: u16,
    probe: ProbeFn,
    command_hook: Option<CommandHook>,
    child_assign: Option<ChildAssignHook>,
    shutting_down: Arc<AtomicBool>,
    inner: Mutex<ManagerInner>,
}

impl BrainManager {
    /// Create a production manager using the desktop executable directory and service profile.
    pub fn for_desktop(official: bool) -> Self {
        Self {
            official,
            paths_override: None,
            start_timeout: DEFAULT_START_TIMEOUT,
            graceful_stop_timeout: DEFAULT_GRACEFUL_STOP_TIMEOUT,
            probe_timeout: PROBE_TOTAL_TIMEOUT,
            fallback_ports: FALLBACK_PORTS,
            probe: Arc::new(probe_listener),
            command_hook: None,
            child_assign: None,
            shutting_down: Arc::new(AtomicBool::new(false)),
            inner: Mutex::new(ManagerInner {
                running: None,
                last_launch: None,
                hotfix_epoch: 0,
                active_hotfix_epoch: 0,
            }),
        }
    }

    /// Register a hook run immediately after spawning the Brain child process
    /// (e.g. assigning it to the desktop app's Windows `ChildJob`).
    pub fn with_child_assign(mut self, hook: ChildAssignHook) -> Self {
        self.child_assign = Some(hook);
        self
    }

    #[cfg(test)]
    fn for_test(
        official: bool,
        paths: BrainRuntimePaths,
        start_timeout: Duration,
        graceful_stop_timeout: Duration,
        probe: ProbeFn,
        command_hook: CommandHook,
    ) -> Self {
        Self {
            official,
            paths_override: Some(paths),
            start_timeout,
            graceful_stop_timeout,
            probe_timeout: Duration::from_millis(800),
            fallback_ports: FALLBACK_PORTS,
            probe,
            command_hook: Some(command_hook),
            child_assign: None,
            shutting_down: Arc::new(AtomicBool::new(false)),
            inner: Mutex::new(ManagerInner {
                running: None,
                last_launch: None,
                hotfix_epoch: 0,
                active_hotfix_epoch: 0,
            }),
        }
    }

    fn runtime_paths(&self) -> Result<BrainRuntimePaths, String> {
        match &self.paths_override {
            Some(p) => Ok(p.clone()),
            None => BrainRuntimePaths::discover_desktop(),
        }
    }

    /// Ensure a resident StarDive Brain matching `fingerprint` is running and listening.
    ///
    /// - Reuses the existing PID when alive and the normalized fingerprint matches.
    /// - Gracefully restarts when the fingerprint changed, hotfix changed, or the previous
    ///   child exited.
    pub fn ensure_running(&self, fingerprint: BrainFingerprint) -> Result<BrainEndpoint, String> {
        self.ensure_running_with_keys(fingerprint, &BTreeMap::new())
    }

    /// Ensure a resident StarDive Brain matching `fingerprint` is running, injecting
    /// `keys` strictly into the child process environment (ignored for official builds
    /// and `raixis:*` providers).
    pub fn ensure_running_with_keys(
        &self,
        fingerprint: BrainFingerprint,
        keys: &BTreeMap<String, String>,
    ) -> Result<BrainEndpoint, String> {
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        self.ensure_locked(&mut inner, fingerprint, keys)
    }

    /// Return the currently running managed Brain endpoint snapshot, if still alive.
    pub fn current_endpoint(&self) -> Option<BrainEndpoint> {
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(running) = inner.running.as_mut()
            && matches!(running.child.try_wait(), Ok(None))
        {
            return Some(running.endpoint.clone());
        }
        None
    }

    /// Gracefully restart the resident Brain after applying a PR #241 signed hotfix.
    ///
    /// - If a Brain is currently running, stops it cleanly, refreshes the active hotfix
    ///   version from `active.json`, and restarts it immediately.
    /// - If no Brain is running yet, advances the hotfix epoch and returns `Ok(None)` so
    ///   the next [`Self::ensure_running`] starts with the newly applied patch.
    pub fn restart_for_hotfix(&self) -> Result<Option<BrainEndpoint>, String> {
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        inner.hotfix_epoch = inner.hotfix_epoch.wrapping_add(1);
        let was_running = inner
            .running
            .as_mut()
            .is_some_and(|r| matches!(r.child.try_wait(), Ok(None)));
        let previous = inner
            .running
            .as_ref()
            .map(|r| r.fingerprint.clone())
            .or_else(|| inner.last_launch.as_ref().map(|(fp, _)| fp.clone()));
        let prev_keys = inner.last_launch.as_ref().map(|(_, k)| k.clone()).unwrap_or_default();

        self.stop_locked(&mut inner);

        if !was_running {
            return Ok(None);
        }
        let Some(mut fp) = previous else {
            return Ok(None);
        };
        // Force re-reading the newly activated PR #241 hotfix version from disk.
        fp.hotfix_version = None;
        let endpoint = self.ensure_locked(&mut inner, fp, &prev_keys)?;
        Ok(Some(endpoint))
    }

    /// Stop the currently running resident Brain (e.g. after login, logout, or API key
    /// changes) WITHOUT latching app-exit shutdown, so the next [`Self::ensure_running`]
    /// spawns a fresh Brain picking up the updated credentials.
    pub fn stop_resident(&self) {
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        self.stop_locked(&mut inner);
    }

    /// Stop the resident Brain only when it was launched with `--external-control`.
    /// Used when the user disables the external MCP toggle so external processes lose
    /// access immediately without racing against a newly started non-MCP Brain.
    pub fn stop_resident_if_external_control(&self) {
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        let has_flag = inner
            .running
            .as_ref()
            .is_some_and(|r| r.fingerprint.extra_args.iter().any(|a| a == "--external-control"));
        if has_flag {
            self.stop_locked(&mut inner);
        }
    }

    /// Lock-free shutdown request that immediately aborts any in-flight startup wait loop
    /// without contending on `self.inner`. Call before joining `SessionHost` on app exit.
    pub fn request_shutdown(&self) {
        self.shutting_down.store(true, Ordering::Release);
    }

    /// Release the child's `stdin` write handle (signaling `FREEFALL_EXIT_WITH_APP=1` EOF),
    /// wait up to the graceful timeout, and force-kill if still alive. Idempotent.
    /// Sets `shutting_down` BEFORE acquiring `self.inner` so any in-flight 30 s startup
    /// wait aborts promptly instead of blocking app exit.
    pub fn shutdown(&self) {
        self.request_shutdown();
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        self.stop_locked(&mut inner);
    }

    fn ensure_locked(
        &self,
        inner: &mut ManagerInner,
        fingerprint: BrainFingerprint,
        keys: &BTreeMap<String, String>,
    ) -> Result<BrainEndpoint, String> {
        let mut rolled_back_from: Option<String> = None;
        let mut fp_arg = fingerprint;
        loop {
            if self.shutting_down.load(Ordering::Acquire) {
                return Err("StarDive 正在退出，已取消启动本机服务。".into());
            }
            let paths = self.runtime_paths()?;
            let detected_hotfix = if rolled_back_from.is_some() {
                None
            } else {
                read_active_hotfix_version(&paths.root_dir.join("brain"), &paths.patch_root)
            };
            let (mut target_fp, ip) = fp_arg.normalized(self.official, detected_hotfix, keys)?;

            if let Some(running) = inner.running.as_mut() {
                let alive = matches!(running.child.try_wait(), Ok(None));
                let same_fp =
                    running.fingerprint.can_serve(&target_fp) && inner.active_hotfix_epoch == inner.hotfix_epoch;
                if alive && same_fp && tcp_listening(running.addr) {
                    return Ok(running.endpoint.clone());
                }
            }

            // Fingerprint changed, hotfix changed, or previous child exited -> stop cleanly first.
            self.stop_locked(inner);

            if self.shutting_down.load(Ordering::Acquire) {
                return Err("StarDive 正在退出，已取消启动本机服务。".into());
            }

            let selected = select_port(ip, target_fp.port, self.fallback_ports, &|addr| {
                (self.probe)(addr, self.probe_timeout)
            })?;
            let token = generate_owner_token()?;

            std::fs::create_dir_all(&paths.service_home).map_err(|_| "无法创建 StarDive 服务运行目录".to_string())?;

            let (mut cmd, used_boot) = if let Some(hook) = &self.command_hook {
                (
                    hook(&paths, selected.addr, &target_fp, &token, keys, self.official)?,
                    true,
                )
            } else {
                let plan = build_launch_plan(&paths, selected.addr, &target_fp)?;
                (
                    build_command(&plan, &paths, &target_fp, &token, keys, self.official),
                    plan.used_boot,
                )
            };
            let attempted_hotfix = if used_boot {
                target_fp.hotfix_version.clone()
            } else {
                None
            };

            let mut child = cmd
                .stdin(Stdio::piped())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped())
                .spawn()
                .map_err(|e| format!("无法启动 StarDive 本机服务：{e}"))?;
            if let Some(assign) = &self.child_assign {
                assign(&child);
            }
            let process_tree = crate::ChildJob::create().filter(|job| job.assign(&child).is_ok());

            let pid = child.id();
            let mut stdin = child.stdin.take();
            let stdin_payload = build_secrets_stdin_payload(&token, keys, &target_fp, self.official);
            if let Some(ref mut pipe) = stdin {
                let _ = pipe.write_all(stdin_payload.as_bytes());
                let _ = pipe.flush();
            }
            let output_tail = Arc::new(Mutex::new(VecDeque::with_capacity(KEEP_LOG_LINES)));
            let log_file = RotatingBrainLog::open(paths.log_dir.clone(), BRAIN_LOG_MAX_BYTES, BRAIN_LOG_BACKUPS)
                .map(|log| Arc::new(Mutex::new(log)));
            let secrets = collect_redaction_secrets(keys, &token);
            let mut readers = Vec::new();
            if let Some(out) = child.stdout.take() {
                readers.push(spawn_log_reader(
                    "stardive-brain-stdout",
                    out,
                    output_tail.clone(),
                    log_file.clone(),
                    secrets.clone(),
                ));
            }
            if let Some(err) = child.stderr.take() {
                readers.push(spawn_log_reader(
                    "stardive-brain-stderr",
                    err,
                    output_tail.clone(),
                    log_file,
                    secrets,
                ));
            }

            let endpoint = BrainEndpoint {
                ws_url: format_ws_url(selected.addr),
                owner_token: token,
                pid,
                host: selected.addr.ip().to_string(),
                port: selected.addr.port(),
                requested_port: target_fp.port,
                moved_note: selected.moved_note,
            };

            let mut running = RunningBrain {
                child,
                process_tree,
                stdin,
                endpoint: endpoint.clone(),
                addr: selected.addr,
                fingerprint: target_fp.clone(),
                output_tail,
                readers,
            };

            let deadline = Instant::now() + self.start_timeout;
            loop {
                if self.shutting_down.load(Ordering::Acquire) {
                    stop_running(running, Duration::from_millis(500));
                    return Err("StarDive 正在退出，已停止本机服务。".into());
                }
                if let Ok(Some(status)) = running.child.try_wait() {
                    let tail = format_tail(&running.output_tail);
                    stop_running(running, self.graceful_stop_timeout);
                    let rollback_note = match attempted_hotfix
                        .as_deref()
                        .map(|ver| record_hotfix_health(&paths.patch_root, ver, false))
                    {
                        Some(HotfixHealthOutcome::RolledBack { from_version, .. }) => {
                            crate::log_bridge_note(
                                "WARNING",
                                "hotfix_rolled_back",
                                None,
                                None,
                                Some(MAX_HOTFIX_FAILURES),
                            );
                            if rolled_back_from.is_none() {
                                rolled_back_from = Some(from_version);
                                break;
                            }
                            format!(" 热更新 {from_version} 连续启动失败，已自动回滚至内置版本。")
                        }
                        Some(HotfixHealthOutcome::Watching { failures, .. }) => {
                            crate::log_bridge_note("WARNING", "hotfix_startup_failed", None, None, Some(failures));
                            String::new()
                        }
                        _ => rolled_back_from
                            .as_deref()
                            .map(|ver| {
                                format!(" 热更新 {ver} 连续启动失败，已自动回滚至内置版本，但内置版本仍启动失败。")
                            })
                            .unwrap_or_default(),
                    };
                    return Err(format!(
                        "StarDive 本机服务在监听 {} 前提前退出（{}）。{}{}",
                        selected.addr,
                        describe_status(status),
                        rollback_note,
                        tail
                    ));
                }
                if tcp_listening(selected.addr)
                    && (self.probe)(selected.addr, self.probe_timeout) == PortListener::StarDive
                {
                    if self.shutting_down.load(Ordering::Acquire) {
                        stop_running(running, Duration::from_millis(500));
                        return Err("StarDive 正在退出，已停止本机服务。".into());
                    }
                    if let Some(ver) = attempted_hotfix.as_deref() {
                        match record_hotfix_health(&paths.patch_root, ver, true) {
                            HotfixHealthOutcome::Confirmed(_) => {
                                crate::log_bridge_note("INFO", "hotfix_confirmed", None, None, None);
                            }
                            HotfixHealthOutcome::Fallback(_) => {
                                crate::log_bridge_note("WARNING", "hotfix_fallback_unconfirmed", None, None, None);
                            }
                            HotfixHealthOutcome::RolledBack { .. } => {
                                crate::log_bridge_note(
                                    "WARNING",
                                    "hotfix_rolled_back",
                                    None,
                                    None,
                                    Some(MAX_HOTFIX_FAILURES),
                                );
                                running.fingerprint.hotfix_version = None;
                                target_fp.hotfix_version = None;
                            }
                            _ => {}
                        }
                    }
                    inner.running = Some(running);
                    inner.last_launch = Some((target_fp, keys.clone()));
                    inner.active_hotfix_epoch = inner.hotfix_epoch;
                    return Ok(endpoint);
                }
                if Instant::now() >= deadline {
                    let tail = format_tail(&running.output_tail);
                    stop_running(running, self.graceful_stop_timeout);
                    let rollback_note = match attempted_hotfix
                        .as_deref()
                        .map(|ver| record_hotfix_health(&paths.patch_root, ver, false))
                    {
                        Some(HotfixHealthOutcome::RolledBack { from_version, .. }) => {
                            crate::log_bridge_note(
                                "WARNING",
                                "hotfix_rolled_back",
                                None,
                                None,
                                Some(MAX_HOTFIX_FAILURES),
                            );
                            if rolled_back_from.is_none() {
                                rolled_back_from = Some(from_version);
                                break;
                            }
                            format!(" 热更新 {from_version} 连续启动超时，已自动回滚至内置版本。")
                        }
                        Some(HotfixHealthOutcome::Watching { failures, .. }) => {
                            crate::log_bridge_note("WARNING", "hotfix_startup_timeout", None, None, Some(failures));
                            String::new()
                        }
                        _ => rolled_back_from
                            .as_deref()
                            .map(|ver| {
                                format!(" 热更新 {ver} 连续启动超时，已自动回滚至内置版本，但内置版本仍启动超时。")
                            })
                            .unwrap_or_default(),
                    };
                    return Err(format!(
                        "StarDive 本机服务在 {} 秒内未就绪（{}），已停止。{}{}",
                        self.start_timeout.as_secs(),
                        selected.addr,
                        rollback_note,
                        tail
                    ));
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            fp_arg.hotfix_version = None;
            continue;
        }
    }

    fn stop_locked(&self, inner: &mut ManagerInner) {
        if let Some(running) = inner.running.take() {
            stop_running(running, self.graceful_stop_timeout);
        }
    }
}

impl Drop for BrainManager {
    fn drop(&mut self) {
        self.shutdown();
    }
}

fn stop_running(mut running: RunningBrain, grace: Duration) {
    // Drop stdin FIRST so `FREEFALL_EXIT_WITH_APP=1` sees EOF and exits cleanly.
    drop(running.stdin.take());

    let deadline = Instant::now() + grace;
    let mut exited = matches!(running.child.try_wait(), Ok(Some(_)));
    while !exited && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(25));
        exited = matches!(running.child.try_wait(), Ok(Some(_)));
    }
    if !exited {
        let _ = running.child.kill();
        let _ = running.child.wait();
    }
    // Close this generation's job before waiting for EOF. A descendant may
    // have escaped assignment or inherited a pipe before the job was attached.
    drop(running.process_tree.take());
    let drain_until = Instant::now() + Duration::from_millis(250);
    for reader in running.readers.drain(..) {
        while !reader.is_finished() && Instant::now() < drain_until {
            std::thread::sleep(Duration::from_millis(5));
        }
        if reader.is_finished() {
            let _ = reader.join();
        }
    }
}

/// Generate a 32-byte OS CSPRNG random owner token as 64 lowercase hex characters,
/// reusing the shared implementation in `freefall_client_core::owner`.
pub fn generate_owner_token() -> Result<String, String> {
    freefall_client_core::owner::random_hex().map_err(|_| "无法生成 StarDive 安全随机数".into())
}

fn hex_lower(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        use std::fmt::Write as _;
        let _ = write!(&mut out, "{b:02x}");
    }
    out
}

/// Normalize and validate a loopback bind host.
pub fn parse_loopback_host(host: &str) -> Result<IpAddr, String> {
    let trimmed = host.trim();
    if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("localhost") {
        return Ok(IpAddr::V4(Ipv4Addr::LOCALHOST));
    }
    let unbracketed = trimmed
        .strip_prefix('[')
        .and_then(|s| s.strip_suffix(']'))
        .unwrap_or(trimmed);
    let ip: IpAddr = unbracketed
        .parse()
        .map_err(|_| format!("无效的 StarDive 监听地址：{trimmed}"))?;
    if !ip.is_loopback() {
        return Err("StarDive 本机服务仅允许监听本机回环地址。".into());
    }
    Ok(ip)
}

/// Format a literal loopback WebSocket URL (never `"localhost"`).
pub fn format_ws_url(addr: SocketAddr) -> String {
    match addr.ip() {
        IpAddr::V4(ip) => format!("ws://{ip}:{}/v1/session", addr.port()),
        IpAddr::V6(ip) => format!("ws://[{ip}]:{}/v1/session", addr.port()),
    }
}

/// Check whether a TCP listener accepts connections on `addr`.
pub fn tcp_listening(addr: SocketAddr) -> bool {
    TcpStream::connect_timeout(&addr, PROBE_CONNECT_TIMEOUT).is_ok()
}

/// Probe `addr` via `/v1/freefall-probe` (RFC 6455 WebSocket upgrade) using the shared
/// `freefall_client_core::owner::listener` implementation.
pub fn probe_listener(addr: SocketAddr, timeout: Duration) -> PortListener {
    match freefall_client_core::owner::listener(addr, timeout) {
        core_owner::Listener::Nothing => PortListener::Nothing,
        core_owner::Listener::StarDive => PortListener::StarDive,
        core_owner::Listener::Other => PortListener::Other,
        core_owner::Listener::Kept => PortListener::Reserved,
    }
}

/// Select the bind address for launching our managed StarDive Brain:
/// - `Nothing` on `requested`: use `requested` directly.
/// - `StarDive` / `Other` / `Reserved` on `requested`: never overwrite or adopt an
///   external listener; roll forward across up to `fallback_ports` consecutive ports
///   (`requested + 1 ..= requested + fallback_ports`) until a `Nothing` port is found.
pub fn select_port(
    ip: IpAddr,
    requested: u16,
    fallback_ports: u16,
    probe: &dyn Fn(SocketAddr) -> PortListener,
) -> Result<SelectedPort, String> {
    if !ip.is_loopback() {
        return Err("StarDive 本机服务仅允许监听本机回环地址。".into());
    }
    if requested == 0 {
        return Err("无效的 StarDive 服务端口（不能为 0）。".into());
    }
    let primary = SocketAddr::new(ip, requested);
    let primary_listener = probe(primary);
    match primary_listener {
        PortListener::Nothing => Ok(SelectedPort {
            addr: primary,
            moved_note: None,
        }),
        PortListener::StarDive | PortListener::Other | PortListener::Reserved => {
            for offset in 1..=fallback_ports {
                let Some(cand_port) = requested.checked_add(offset) else {
                    break;
                };
                let cand = SocketAddr::new(ip, cand_port);
                if probe(cand) == PortListener::Nothing {
                    let note = if primary_listener == PortListener::StarDive {
                        format!(
                            "端口 {requested} 已被其他 StarDive 服务占用，StarDive 本机服务已自动切换至端口 {cand_port}。"
                        )
                    } else {
                        format!(
                            "端口 {requested} 已被其他程序占用（非 StarDive 服务），StarDive 本机服务已自动切换至端口 {cand_port}。"
                        )
                    };
                    return Ok(SelectedPort {
                        addr: cand,
                        moved_note: Some(note),
                    });
                }
            }
            if primary_listener == PortListener::StarDive {
                Err(format!(
                    "端口 {requested}（被其他 StarDive 服务占用）及后续 {fallback_ports} 个端口均已被占用，本应用未复用外部服务，无法启动。"
                ))
            } else {
                Err(format!(
                    "端口 {requested} 及后续 {fallback_ports} 个端口均已被占用，StarDive 本机服务无法启动。"
                ))
            }
        }
    }
}

/// Build the launch command plan preserving PR #241 `brain/boot.py` hot-updates
/// and entering via the registered `stardive serve` CLI entry point.
pub fn build_launch_plan(
    paths: &BrainRuntimePaths,
    addr: SocketAddr,
    fingerprint: &BrainFingerprint,
) -> Result<LaunchPlan, String> {
    let mut serve_args = vec![
        "serve".to_string(),
        "--host".to_string(),
        addr.ip().to_string(),
        "--port".to_string(),
        addr.port().to_string(),
        "--only-named-hosted".to_string(),
    ];
    let has_config_flag = fingerprint
        .extra_args
        .iter()
        .any(|a| a == "--config" || a.starts_with("--config="));
    let desktop_toml = paths.root_dir.join("desktop.toml");
    if !has_config_flag && desktop_toml.is_file() {
        serve_args.push("--config".into());
        serve_args.push(desktop_toml.to_string_lossy().into_owned());
    }
    if !fingerprint.provider_spec.trim().is_empty() {
        serve_args.push("--app-provider".into());
        serve_args.push(fingerprint.provider_spec.trim().to_string());
    }
    serve_args.extend(fingerprint.extra_args.iter().cloned());

    let brain_dir = paths.root_dir.join("brain");
    let python = brain_dir.join("python").join("python.exe");
    let boot = brain_dir.join("boot.py");
    let current_dir = paths.root_dir.is_dir().then(|| paths.root_dir.clone());

    if python.is_file() && boot.is_file() {
        let mut args = vec![
            "-I".into(),
            "-B".into(),
            "-X".into(),
            "utf8".into(),
            "-u".into(),
            boot.to_string_lossy().into_owned(),
            "--patch-root".into(),
            paths.patch_root.to_string_lossy().into_owned(),
            "stardive".into(),
        ];
        args.extend(serve_args);
        return Ok(LaunchPlan {
            program: python,
            args,
            used_boot: true,
            current_dir,
        });
    }

    for candidate in [
        brain_dir.join("python").join("Scripts").join("stardive.exe"),
        paths.root_dir.join("stardive.exe"),
    ] {
        if candidate.is_file() {
            return Ok(LaunchPlan {
                program: candidate,
                args: serve_args,
                used_boot: false,
                current_dir,
            });
        }
    }

    if python.is_file() {
        let mut args = vec![
            "-I".into(),
            "-B".into(),
            "-X".into(),
            "utf8".into(),
            "-u".into(),
            "-c".into(),
            STARDIVE_CONSOLE_SHIM.into(),
        ];
        args.extend(serve_args);
        return Ok(LaunchPlan {
            program: python,
            args,
            used_boot: false,
            current_dir,
        });
    }

    Err("未找到 StarDive 内置运行服务（brain/python/python.exe）。".into())
}

/// Build the single-line JSON secret payload delivered over stdin before the
/// Brain starts watching stdin EOF for parent exit. Keeps the owner token and
/// API key values out of child process environment variables.
pub fn build_secrets_stdin_payload(
    owner_token: &str,
    keys: &BTreeMap<String, String>,
    fingerprint: &BrainFingerprint,
    forced_official: bool,
) -> String {
    let is_official = forced_official || fingerprint.edition.trim().eq_ignore_ascii_case("official");
    let vendor = fingerprint
        .provider_spec
        .split(':')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    let is_raixis = is_raixis_vendor(&vendor);
    let mut key_map = serde_json::Map::new();
    if !is_official && !is_raixis {
        for (k, v) in keys {
            let name = k.trim();
            if name.is_empty()
                || v.is_empty()
                || name.eq_ignore_ascii_case(OWNER_TOKEN_ENV)
                || name.eq_ignore_ascii_case("STARDIVE_EDITION")
            {
                continue;
            }
            key_map.insert(name.to_string(), serde_json::Value::String(v.clone()));
        }
    }
    let mut root = serde_json::Map::new();
    root.insert("schema".into(), serde_json::Value::from(1));
    if !owner_token.is_empty() {
        root.insert("owner_token".into(), serde_json::Value::String(owner_token.to_string()));
    }
    if !key_map.is_empty() {
        root.insert("keys".into(), serde_json::Value::Object(key_map));
    }
    let mut encoded = serde_json::Value::Object(root).to_string();
    encoded.push('\n');
    encoded
}

/// Compute the scrubbed + configured environment map for a Brain launch.
/// Secrets (`owner_token` and API key values) are delivered over stdin instead
/// of environment variables so local process listings never expose them.
pub fn build_child_env(
    base_env: &[(String, String)],
    paths: &BrainRuntimePaths,
    fingerprint: &BrainFingerprint,
    _owner_token: &str,
    keys: &BTreeMap<String, String>,
    forced_official: bool,
) -> BTreeMap<String, String> {
    let mut env = BTreeMap::new();
    for (k, v) in base_env {
        if !should_scrub_inherited_env(k) {
            env.insert(k.clone(), v.clone());
        }
    }

    let is_official = forced_official || fingerprint.edition.trim().eq_ignore_ascii_case("official");
    let home = paths.service_home.to_string_lossy().into_owned();
    env.insert("HOME".into(), home.clone());
    env.insert("USERPROFILE".into(), home);
    env.insert("PYTHONUNBUFFERED".into(), "1".into());
    env.insert(EXIT_WITH_APP_ENV.into(), "1".into());
    env.insert(SECRETS_STDIN_ENV.into(), "1".into());

    if is_official {
        env.insert("STARDIVE_EDITION".into(), "official".into());
    } else {
        let vendor = fingerprint
            .provider_spec
            .split(':')
            .next()
            .unwrap_or("")
            .trim()
            .to_ascii_lowercase();
        let is_raixis = is_raixis_vendor(&vendor);
        if !is_raixis {
            let mut key_names = Vec::new();
            for (k, v) in keys {
                let name = k.trim();
                if name.is_empty()
                    || v.is_empty()
                    || name.eq_ignore_ascii_case(OWNER_TOKEN_ENV)
                    || name.eq_ignore_ascii_case("STARDIVE_EDITION")
                {
                    continue;
                }
                key_names.push(name.to_string());
            }
            if !key_names.is_empty() {
                key_names.sort();
                key_names.dedup();
                env.insert("FREEFALL_APP_KEYS".into(), key_names.join(","));
            }
            if let Some(base_url) = fingerprint.base_url.as_deref().map(str::trim).filter(|s| !s.is_empty())
                && is_valid_vendor(&vendor)
            {
                let env_name = format!("FREEFALL_{}_BASE_URL", vendor.to_ascii_uppercase().replace('-', "_"));
                env.insert(env_name, base_url.to_string());
                env.insert("FREEFALL_APP_BASE_URLS".into(), vendor.clone());
            } else if vendor == "bailian" {
                env.insert("FREEFALL_BAILIAN_PLATFORM".into(), "qianwen".into());
            }
        }
    }

    for (k, v) in load_voice_opt_in_env(&paths.root_dir) {
        env.entry(k).or_insert(v);
    }
    // Allow the desktop Brain to honor the user's per-call voice reply switch out of the box
    // (actual playback is still gated strictly by each `live.start` request's `speak` boolean).
    env.entry(QWEN_NATIVE_AUDIO_ENV.into()).or_insert_with(|| "1".into());

    for (k, v) in &fingerprint.extra_env {
        let name = k.trim();
        let val = v.trim();
        if name.is_empty() || val.is_empty() || is_blocked_extra_env(name, is_official) {
            continue;
        }
        env.insert(name.to_string(), val.to_string());
    }

    env
}

fn build_command(
    plan: &LaunchPlan,
    paths: &BrainRuntimePaths,
    fingerprint: &BrainFingerprint,
    owner_token: &str,
    keys: &BTreeMap<String, String>,
    forced_official: bool,
) -> Command {
    let base: Vec<(String, String)> = std::env::vars_os()
        .map(|(k, v)| (k.to_string_lossy().into_owned(), v.to_string_lossy().into_owned()))
        .collect();
    let child_env = build_child_env(&base, paths, fingerprint, owner_token, keys, forced_official);
    let mut cmd = Command::new(&plan.program);
    cmd.args(&plan.args)
        .env_clear()
        .envs(child_env)
        .creation_flags(CREATE_NO_WINDOW);
    if let Some(dir) = &plan.current_dir {
        cmd.current_dir(dir);
    }
    cmd
}

fn should_scrub_inherited_env(name: &str) -> bool {
    let upper = name.to_ascii_uppercase();
    if upper == QWEN_NATIVE_AUDIO_ENV {
        return false;
    }
    ["STARDIVE_", "FREEFALL_", "SEEDDIVE_", "RAIXIS_", "PYTHON"]
        .iter()
        .any(|prefix| upper.starts_with(prefix))
        || upper.ends_with("_BASE_URL")
        || upper.ends_with("_API_KEY")
        || upper == "BROWSER"
}

fn is_blocked_extra_env(name: &str, is_official: bool) -> bool {
    let upper = name.to_ascii_uppercase();
    if upper == OWNER_TOKEN_ENV
        || upper == "STARDIVE_EDITION"
        || upper == EXIT_WITH_APP_ENV
        || upper.ends_with("_API_KEY")
        || upper == "RAIXIS_ACCESS_TOKEN"
    {
        return true;
    }
    if is_official && (upper == "FREEFALL_APP_BASE_URLS" || upper.ends_with("_BASE_URL")) {
        return true;
    }
    false
}

fn is_valid_vendor(vendor: &str) -> bool {
    !vendor.is_empty()
        && vendor
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

/// Detect the active PR #241 hotfix version from `<patch_root>/active.json`
/// validated against `<brain_dir>/manifest.json`.
pub fn read_active_hotfix_version(brain_dir: &Path, patch_root: &Path) -> Option<String> {
    let active_path = patch_root.join("active.json");
    let meta = std::fs::symlink_metadata(&active_path).ok()?;
    if meta.file_type().is_symlink() || !meta.is_file() || meta.len() > MAX_ACTIVE_JSON_BYTES {
        return None;
    }
    let active: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(&active_path).ok()?).ok()?;
    if active.get("schema").and_then(serde_json::Value::as_i64) != Some(1) {
        return None;
    }
    let failures = active.get("failures").and_then(serde_json::Value::as_i64).unwrap_or(0);
    if failures >= MAX_HOTFIX_FAILURES {
        return None;
    }
    let patch_version = active.get("patch_version").and_then(serde_json::Value::as_str)?.trim();
    let rel_path = active.get("path").and_then(serde_json::Value::as_str)?.trim();
    if patch_version.is_empty()
        || patch_version.contains("..")
        || patch_version.contains('/')
        || patch_version.contains('\\')
        || rel_path.is_empty()
        || rel_path.contains("..")
    {
        return None;
    }

    // If `brain/manifest.json` exists, require exact base_version + deps_sha256 match
    // just like `scripts/brain_boot.py::select_overlay`.
    let manifest_path = brain_dir.join("manifest.json");
    if let Ok(mmeta) = std::fs::symlink_metadata(&manifest_path)
        && !mmeta.file_type().is_symlink()
        && mmeta.is_file()
        && let Ok(text) = std::fs::read_to_string(&manifest_path)
        && let Ok(manifest) = serde_json::from_str::<serde_json::Value>(&text)
    {
        let bundled_ver = manifest
            .get("freefall")
            .and_then(|f| f.get("version"))
            .and_then(serde_json::Value::as_str)
            .unwrap_or("");
        let deps_sha = manifest
            .get("deps_sha256")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("");
        if !bundled_ver.is_empty()
            && active.get("base_version").and_then(serde_json::Value::as_str) != Some(bundled_ver)
        {
            return None;
        }
        if !deps_sha.is_empty() && active.get("deps_sha256").and_then(serde_json::Value::as_str) != Some(deps_sha) {
            return None;
        }
    }

    let overlay_init = patch_root.join(rel_path).join("freefall").join("__init__.py");
    if !overlay_init.is_file() {
        return None;
    }
    let verified_dir = patch_root.join("verified").join(patch_version);
    for required in ["stardive-hotfix.json", "stardive-hotfix.json.sig"] {
        let p = verified_dir.join(required);
        let Ok(vmeta) = std::fs::symlink_metadata(&p) else {
            return None;
        };
        if vmeta.file_type().is_symlink()
            || (vmeta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0
            || !vmeta.is_file()
        {
            return None;
        }
    }
    Some(patch_version.to_string())
}

/// Result of recording startup health for a PR #241 pure-Python brain hotfix.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HotfixHealthOutcome {
    None,
    Confirmed(String),
    Fallback(String),
    Watching {
        version: String,
        failures: i64,
    },
    RolledBack {
        from_version: String,
        to_version: Option<String>,
    },
}

fn read_patch_json(path: &Path) -> Option<serde_json::Value> {
    let meta = std::fs::symlink_metadata(path).ok()?;
    if meta.file_type().is_symlink()
        || (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0
        || !meta.is_file()
        || meta.len() > MAX_ACTIVE_JSON_BYTES
    {
        return None;
    }
    let text = std::fs::read_to_string(path).ok()?;
    serde_json::from_str(&text).ok()
}

fn atomic_write_patch_json(patch_root: &Path, target_name: &str, value: &serde_json::Value) -> bool {
    use std::os::windows::ffi::OsStrExt;
    use windows::Win32::Storage::FileSystem::{MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH, MoveFileExW};
    use windows::core::PCWSTR;

    if is_symlink_or_reparse(patch_root) || std::fs::create_dir_all(patch_root).is_err() {
        return false;
    }
    let target = patch_root.join(target_name);
    if is_symlink_or_reparse(&target) {
        return false;
    }
    let Ok(mut raw) = serde_json::to_vec_pretty(value) else {
        return false;
    };
    raw.push(b'\n');
    let nonce = generate_owner_token().unwrap_or_else(|_| format!("{}", std::process::id()));
    let tmp = patch_root.join(format!(
        ".{target_name}-{}-{}.tmp",
        std::process::id(),
        &nonce[..nonce.len().min(8)]
    ));
    let write_ok = File::create(&tmp)
        .and_then(|mut fh| {
            fh.write_all(&raw)?;
            fh.sync_all()
        })
        .is_ok();
    if !write_ok {
        let _ = std::fs::remove_file(&tmp);
        return false;
    }
    let src_w: Vec<u16> = tmp.as_os_str().encode_wide().chain(std::iter::once(0)).collect();
    let dst_w: Vec<u16> = target.as_os_str().encode_wide().chain(std::iter::once(0)).collect();
    // SAFETY: both wide buffers are NUL-terminated and live across the Win32 call.
    let replaced = unsafe {
        MoveFileExW(
            PCWSTR(src_w.as_ptr()),
            PCWSTR(dst_w.as_ptr()),
            MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH,
        )
        .is_ok()
    };
    if !replaced {
        let _ = std::fs::remove_file(&tmp);
    }
    replaced
}

fn clear_active_hotfix_files(patch_root: &Path) {
    for name in ["active.json", "runtime.json"] {
        let path = patch_root.join(name);
        if !is_symlink_or_reparse(&path) {
            let _ = std::fs::remove_file(path);
        }
    }
}

/// Record startup health for `expected_version` in `<patch_root>/active.json`:
/// - When `ok == true`: confirms `healthy = true, failures = 0` ONLY if `<patch_root>/runtime.json`
///   proves `expected_version` actually loaded (not a fallback to bundled brain) and `failures < 2`.
/// - When `ok == false`: increments `failures` atomically; removes `active.json` once
///   `failures >= MAX_HOTFIX_FAILURES` to roll back to the bundled Brain.
pub fn record_hotfix_health(patch_root: &Path, expected_version: &str, ok: bool) -> HotfixHealthOutcome {
    let active_path = patch_root.join("active.json");
    let runtime_path = patch_root.join("runtime.json");
    let runtime = read_patch_json(&runtime_path);
    let Some(mut active) = read_patch_json(&active_path) else {
        if let Some(rt) = runtime
            && rt.get("schema").and_then(serde_json::Value::as_i64) == Some(1)
            && rt.get("rolled_back").and_then(serde_json::Value::as_bool) == Some(true)
        {
            let from = rt
                .get("fallback_from")
                .and_then(serde_json::Value::as_str)
                .unwrap_or(expected_version)
                .to_string();
            let to = rt
                .get("to_version")
                .and_then(serde_json::Value::as_str)
                .map(str::to_string);
            if !is_symlink_or_reparse(&runtime_path) {
                let _ = std::fs::remove_file(&runtime_path);
            }
            return HotfixHealthOutcome::RolledBack {
                from_version: from,
                to_version: to,
            };
        }
        return HotfixHealthOutcome::None;
    };
    if active.get("schema").and_then(serde_json::Value::as_i64) != Some(1) {
        return HotfixHealthOutcome::None;
    }
    let Some(active_ver) = active
        .get("patch_version")
        .and_then(serde_json::Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(str::to_string)
    else {
        return HotfixHealthOutcome::None;
    };
    if active_ver != expected_version {
        return HotfixHealthOutcome::None;
    }
    let base_ver = active
        .get("base_version")
        .and_then(serde_json::Value::as_str)
        .map(str::to_string);
    let failures = active
        .get("failures")
        .and_then(serde_json::Value::as_i64)
        .unwrap_or(MAX_HOTFIX_FAILURES);
    let already_healthy = active.get("healthy").and_then(serde_json::Value::as_bool) == Some(true);

    if ok {
        if failures >= MAX_HOTFIX_FAILURES {
            clear_active_hotfix_files(patch_root);
            return HotfixHealthOutcome::RolledBack {
                from_version: active_ver,
                to_version: base_ver,
            };
        }
        let runtime_confirmed = runtime.as_ref().is_some_and(|rt| {
            rt.get("schema").and_then(serde_json::Value::as_i64) == Some(1)
                && rt.get("fallback").and_then(serde_json::Value::as_bool) != Some(true)
                && rt.get("patch_version").and_then(serde_json::Value::as_str) == Some(active_ver.as_str())
        });
        if !runtime_confirmed {
            return HotfixHealthOutcome::Fallback(active_ver);
        }
        if !already_healthy || failures != 0 {
            if let Some(obj) = active.as_object_mut() {
                obj.insert("healthy".into(), serde_json::Value::Bool(true));
                obj.insert("failures".into(), serde_json::Value::from(0));
            }
            let _ = atomic_write_patch_json(patch_root, "active.json", &active);
        }
        return HotfixHealthOutcome::Confirmed(active_ver);
    }

    if already_healthy {
        return HotfixHealthOutcome::Confirmed(active_ver);
    }
    let next_failures = failures.saturating_add(1);
    if next_failures >= MAX_HOTFIX_FAILURES {
        clear_active_hotfix_files(patch_root);
        return HotfixHealthOutcome::RolledBack {
            from_version: active_ver,
            to_version: base_ver,
        };
    }
    if let Some(obj) = active.as_object_mut() {
        obj.insert("healthy".into(), serde_json::Value::Bool(false));
        obj.insert("failures".into(), serde_json::Value::from(next_failures));
    }
    let _ = atomic_write_patch_json(patch_root, "active.json", &active);
    HotfixHealthOutcome::Watching {
        version: active_ver,
        failures: next_failures,
    }
}

fn is_symlink_or_reparse(path: &Path) -> bool {
    std::fs::symlink_metadata(path)
        .is_ok_and(|m| m.file_type().is_symlink() || (m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0)
}

const BRAIN_LOG_ROTATE_COOLDOWN: Duration = Duration::from_secs(5);
const BRAIN_LOG_ROTATE_RETRY_BYTES: u64 = 64 * 1024;

struct RotatingBrainLog {
    log_dir: PathBuf,
    max_bytes: u64,
    backups: u8,
    file: Option<File>,
    written_bytes: u64,
    next_rotate_retry_at: Option<Instant>,
    next_rotate_retry_bytes: u64,
    suppressed_lines: u64,
    #[cfg(test)]
    rotate_attempts: u64,
    #[cfg(test)]
    fail_rotate_for_test: bool,
}

impl RotatingBrainLog {
    fn open(log_dir: PathBuf, max_bytes: u64, backups: u8) -> Option<Self> {
        Self::open_at(log_dir, max_bytes, backups, Instant::now(), false)
    }

    fn open_at(
        log_dir: PathBuf,
        max_bytes: u64,
        backups: u8,
        now: Instant,
        fail_rotate_for_test: bool,
    ) -> Option<Self> {
        if is_symlink_or_reparse(&log_dir) {
            return None;
        }
        if std::fs::create_dir_all(&log_dir).is_err() || is_symlink_or_reparse(&log_dir) {
            return None;
        }
        let capped = max_bytes.max(1024);
        #[cfg(not(test))]
        let _ = fail_rotate_for_test;
        let mut this = Self {
            log_dir,
            max_bytes: capped,
            backups,
            file: None,
            written_bytes: 0,
            next_rotate_retry_at: None,
            next_rotate_retry_bytes: capped,
            suppressed_lines: 0,
            #[cfg(test)]
            rotate_attempts: 0,
            #[cfg(test)]
            fail_rotate_for_test,
        };
        if !this.rotate_and_reopen(true, now) {
            return None;
        }
        Some(this)
    }

    fn primary_path(&self) -> PathBuf {
        self.log_dir.join("stardive-brain.log")
    }

    fn backup_path(&self, n: u8) -> PathBuf {
        self.log_dir.join(format!("stardive-brain.{n}.log"))
    }

    fn rotate_and_reopen(&mut self, startup: bool, now: Instant) -> bool {
        #[cfg(test)]
        {
            self.rotate_attempts = self.rotate_attempts.saturating_add(1);
        }
        self.file = None;
        if is_symlink_or_reparse(&self.log_dir) {
            return false;
        }
        let primary = self.primary_path();
        if is_symlink_or_reparse(&primary) {
            return false;
        }
        for n in 1..=self.backups.saturating_add(1) {
            if is_symlink_or_reparse(&self.backup_path(n)) {
                return false;
            }
        }
        // Clean up any legacy `.3.log` or excess backup beyond `self.backups`.
        let excess = self.backup_path(self.backups.saturating_add(1));
        if excess.exists() && !is_symlink_or_reparse(&excess) {
            let _ = std::fs::remove_file(&excess);
        }
        let oldest = self.backup_path(self.backups);
        if self.backups > 0 && oldest.exists() && !is_symlink_or_reparse(&oldest) {
            let _ = std::fs::remove_file(&oldest);
        }
        for n in (1..self.backups).rev() {
            let src = self.backup_path(n);
            let dst = self.backup_path(n + 1);
            if src.exists() && !is_symlink_or_reparse(&src) && !is_symlink_or_reparse(&dst) {
                let _ = std::fs::rename(&src, &dst);
            }
        }
        let mut rotated = true;
        if primary.exists() {
            #[cfg(test)]
            let forced_fail = self.fail_rotate_for_test;
            #[cfg(not(test))]
            let forced_fail = false;
            if forced_fail {
                rotated = false;
            } else if self.backups > 0 {
                let dst = self.backup_path(1);
                if is_symlink_or_reparse(&dst) {
                    return false;
                }
                if std::fs::rename(&primary, &dst).is_err() {
                    rotated = false;
                }
            } else if std::fs::remove_file(&primary).is_err() {
                rotated = false;
            }
        }
        if is_symlink_or_reparse(&primary) {
            return false;
        }
        let existing_len = std::fs::symlink_metadata(&primary).map(|m| m.len()).unwrap_or(0);
        // On startup, if rotation failed (e.g. `.1.log` briefly locked by AV/diagnostic report),
        // preserve the previous crash log by appending unless it already exceeds `max_bytes`.
        let should_truncate = rotated || (startup && existing_len > self.max_bytes);
        let opened = if should_truncate {
            OpenOptions::new()
                .create(true)
                .truncate(true)
                .write(true)
                .open(&primary)
        } else {
            OpenOptions::new().create(true).append(true).open(&primary)
        };
        match opened {
            Ok(mut file) => {
                self.written_bytes = if should_truncate {
                    0
                } else {
                    file.metadata().map(|m| m.len()).unwrap_or(existing_len)
                };
                if should_truncate {
                    self.next_rotate_retry_at = None;
                    self.next_rotate_retry_bytes = self.max_bytes;
                    let suppressed = std::mem::take(&mut self.suppressed_lines);
                    if suppressed > 0 {
                        let note = format!("[stardive] log rotation recovered after suppressing {suppressed} line(s)");
                        if writeln!(file, "{note}").is_ok() {
                            self.written_bytes =
                                self.written_bytes.saturating_add((note.len() as u64).saturating_add(1));
                        }
                    }
                } else if !startup || self.written_bytes >= self.max_bytes {
                    self.next_rotate_retry_at = Some(now + BRAIN_LOG_ROTATE_COOLDOWN);
                    self.next_rotate_retry_bytes = self.written_bytes.saturating_add(BRAIN_LOG_ROTATE_RETRY_BYTES);
                } else {
                    self.next_rotate_retry_at = None;
                    self.next_rotate_retry_bytes = self.max_bytes;
                }
                self.file = Some(file);
                true
            }
            Err(_) => {
                self.next_rotate_retry_at = Some(now + BRAIN_LOG_ROTATE_COOLDOWN);
                self.next_rotate_retry_bytes = self.written_bytes.saturating_add(BRAIN_LOG_ROTATE_RETRY_BYTES);
                false
            }
        }
    }

    fn write_line(&mut self, line: &str) {
        self.write_line_at(line, Instant::now());
    }

    fn write_line_at(&mut self, line: &str, now: Instant) {
        let incoming = (line.len() as u64).saturating_add(1);
        let hard_cap = self.max_bytes.saturating_mul(2);
        if self.written_bytes > 0 && self.written_bytes.saturating_add(incoming) > self.max_bytes {
            let cooldown_ready = match self.next_rotate_retry_at {
                None => true,
                Some(retry_at) => {
                    now >= retry_at || self.written_bytes.saturating_add(incoming) >= self.next_rotate_retry_bytes
                }
            };
            if cooldown_ready {
                let _ = self.rotate_and_reopen(false, now);
            }
        }
        if self.written_bytes.saturating_add(incoming) > hard_cap {
            if self.suppressed_lines == 0
                && let Some(ref mut file) = self.file
            {
                let _ = writeln!(
                    file,
                    "[stardive] log rotation blocked; pausing writes at hard cap until file unlocks"
                );
            }
            self.suppressed_lines = self.suppressed_lines.saturating_add(1);
            return;
        }
        if let Some(ref mut file) = self.file
            && writeln!(file, "{line}").is_ok()
        {
            self.written_bytes = self.written_bytes.saturating_add(incoming);
        }
    }
}

fn collect_redaction_secrets(keys: &BTreeMap<String, String>, owner_token: &str) -> Vec<String> {
    let mut secrets: Vec<String> = keys.values().filter(|v| v.len() >= 8).cloned().collect();
    if owner_token.len() >= 8 {
        secrets.push(owner_token.to_string());
    }
    secrets.sort_by_key(|secret| std::cmp::Reverse(secret.len()));
    secrets.dedup();
    secrets
}

fn is_token_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b'+' | b'/' | b'=' | b'~')
}

fn is_b64url_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-')
}

fn redact_bearer_tokens(input: &str) -> String {
    let bytes = input.as_bytes();
    let lower = input.to_ascii_lowercase();
    let lbytes = lower.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        if i + 7 <= bytes.len()
            && &lbytes[i..i + 6] == b"bearer"
            && (i == 0 || !bytes[i - 1].is_ascii_alphanumeric())
            && bytes[i + 6].is_ascii_whitespace()
        {
            let mut j = i + 6;
            while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                j += 1;
            }
            let tok_start = j;
            while j < bytes.len() && is_token_char(bytes[j]) {
                j += 1;
            }
            if j.saturating_sub(tok_start) >= 8 && &input[tok_start..j] != "[redacted]" {
                out.push_str(&input[i..tok_start]);
                out.push_str("[redacted]");
                i = j;
                continue;
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn redact_jwt_tokens(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        if i + 3 <= bytes.len() && &bytes[i..i + 3] == b"eyJ" && (i == 0 || !is_b64url_char(bytes[i - 1])) {
            let mut j = i;
            let mut dots = 0usize;
            let mut seg_len = 0usize;
            let mut valid = true;
            while j < bytes.len() {
                if bytes[j] == b'.' {
                    if seg_len < 4 {
                        valid = false;
                        break;
                    }
                    dots += 1;
                    seg_len = 0;
                    j += 1;
                } else if is_b64url_char(bytes[j]) {
                    seg_len += 1;
                    j += 1;
                } else {
                    break;
                }
            }
            if valid && dots == 2 && seg_len >= 4 && j - i >= 20 {
                out.push_str("[redacted]");
                i = j;
                continue;
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn redact_sk_keys(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        if i + 3 <= bytes.len()
            && &bytes[i..i + 3] == b"sk-"
            && (i == 0 || !(bytes[i - 1].is_ascii_alphanumeric() || bytes[i - 1] == b'_'))
        {
            let mut j = i + 3;
            while j < bytes.len() && (bytes[j].is_ascii_alphanumeric() || matches!(bytes[j], b'_' | b'-')) {
                j += 1;
            }
            if j - (i + 3) >= 8 {
                out.push_str("[redacted]");
                i = j;
                continue;
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn redact_kv_secrets(input: &str) -> String {
    const KEYS: [&str; 9] = [
        "refresh_token",
        "access_token",
        "owner_token",
        "owner_proof",
        "private_key",
        "secret_key",
        "api_key",
        "apikey",
        "authorization",
    ];
    let bytes = input.as_bytes();
    let lower = input.to_ascii_lowercase();
    let lbytes = lower.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        let mut matched: Option<usize> = None;
        if i == 0 || !(bytes[i - 1].is_ascii_alphanumeric() || bytes[i - 1] == b'_') {
            for key in KEYS {
                let klen = key.len();
                if i + klen <= lbytes.len() && &lbytes[i..i + klen] == key.as_bytes() {
                    matched = Some(klen);
                    break;
                }
            }
        }
        if let Some(klen) = matched {
            let mut j = i + klen;
            if j < bytes.len() && matches!(bytes[j], b'"' | b'\'') {
                j += 1;
            }
            while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                j += 1;
            }
            if j < bytes.len() && matches!(bytes[j], b'=' | b':') {
                j += 1;
                while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                    j += 1;
                }
                let quote = if j < bytes.len() && matches!(bytes[j], b'"' | b'\'') {
                    let q = bytes[j];
                    j += 1;
                    Some(q)
                } else {
                    None
                };
                let val_start = j;
                if let Some(q) = quote {
                    while j < bytes.len() && bytes[j] != q {
                        j += 1;
                    }
                } else {
                    while j < bytes.len()
                        && !bytes[j].is_ascii_whitespace()
                        && !matches!(bytes[j], b',' | b';' | b'}' | b']' | b')' | b'&')
                    {
                        j += 1;
                    }
                }
                if j > val_start && &input[val_start..j] != "[redacted]" {
                    out.push_str(&input[i..val_start]);
                    out.push_str("[redacted]");
                    if let Some(q) = quote
                        && j < bytes.len()
                        && bytes[j] == q
                    {
                        out.push(q as char);
                        j += 1;
                    }
                    i = j;
                    continue;
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn redact_line(mut line: String, secrets: &[String]) -> String {
    for secret in secrets {
        if line.contains(secret.as_str()) {
            line = line.replace(secret.as_str(), "[redacted]");
        }
    }
    line = redact_bearer_tokens(&line);
    line = redact_jwt_tokens(&line);
    line = redact_sk_keys(&line);
    redact_kv_secrets(&line)
}

/// Read one newline-delimited record while capping buffered memory at `max_bytes`
/// per line (streaming and discarding any excess bytes up to `\n`).
fn read_bounded_line(reader: &mut impl BufRead, max_bytes: usize, buf: &mut Vec<u8>) -> std::io::Result<Option<bool>> {
    buf.clear();
    let mut saw_any = false;
    let mut truncated = false;
    loop {
        let chunk = reader.fill_buf()?;
        if chunk.is_empty() {
            return Ok(if saw_any { Some(truncated) } else { None });
        }
        saw_any = true;
        let nl = chunk.iter().position(|&b| b == b'\n');
        let take_end = nl.map_or(chunk.len(), |pos| pos + 1);
        let remaining = max_bytes.saturating_sub(buf.len());
        if remaining > 0 {
            let copy_len = take_end.min(remaining);
            buf.extend_from_slice(&chunk[..copy_len]);
            if copy_len < take_end && !(copy_len + 1 == take_end && nl.is_some()) {
                truncated = true;
            }
        } else if !(take_end == 1 && nl == Some(0)) {
            truncated = true;
        }
        reader.consume(take_end);
        if nl.is_some() {
            return Ok(Some(truncated));
        }
    }
}

fn spawn_log_reader(
    thread_name: &'static str,
    stream: impl Read + Send + 'static,
    tail: Arc<Mutex<VecDeque<String>>>,
    log_file: Option<Arc<Mutex<RotatingBrainLog>>>,
    secrets: Vec<String>,
) -> JoinHandle<()> {
    let spawn = std::thread::Builder::new().name(thread_name.into()).spawn(move || {
        let mut reader = BufReader::new(stream);
        let mut buf = Vec::new();
        while let Ok(Some(truncated)) = read_bounded_line(&mut reader, MAX_LOG_LINE_BYTES, &mut buf) {
            let mut raw = String::from_utf8_lossy(&buf).trim_end().to_string();
            buf.clear();
            if truncated {
                raw.push_str(" [truncated]");
            }
            let clean = redact_line(raw, &secrets);
            if let Some(file) = &log_file
                && let Ok(mut guard) = file.lock()
            {
                guard.write_line(&clean);
            }
            if let Ok(mut lines) = tail.lock() {
                if lines.len() >= KEEP_LOG_LINES {
                    lines.pop_front();
                }
                lines.push_back(clean);
            }
        }
    });
    spawn.unwrap_or_else(|_| std::thread::spawn(|| {}))
}

fn format_tail(tail: &Arc<Mutex<VecDeque<String>>>) -> String {
    let guard = tail.lock().unwrap_or_else(|e| e.into_inner());
    let recent: Vec<&str> = guard.iter().rev().take(6).map(String::as_str).collect();
    if recent.is_empty() {
        return "无服务输出日志。".into();
    }
    let mut lines: Vec<&str> = recent.into_iter().rev().collect();
    lines.retain(|l| !l.trim().is_empty());
    if lines.is_empty() {
        "无服务输出日志。".into()
    } else {
        format!("最近输出：\nStarDive: {}", lines.join("\nStarDive: "))
    }
}

fn describe_status(status: ExitStatus) -> String {
    match status.code() {
        Some(code) => format!("退出码 {code}"),
        None => "被信号终止".into(),
    }
}

/// Deterministic SHA-256 fingerprint of non-empty API keys (in-memory only, never raw keys).
fn keys_fingerprint(keys: &BTreeMap<String, String>) -> Option<String> {
    let active: Vec<(&str, &str)> = keys
        .iter()
        .filter(|(k, v)| !k.trim().is_empty() && !v.is_empty())
        .map(|(k, v)| (k.as_str(), v.as_str()))
        .collect();
    if active.is_empty() {
        return None;
    }
    let mut payload = Vec::new();
    for (k, v) in active {
        payload.extend_from_slice(k.as_bytes());
        payload.push(0);
        payload.extend_from_slice(v.as_bytes());
        payload.push(0);
    }
    Some(hex_lower(&freefall_client_core::owner::sha256(&payload)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::{Ipv6Addr, TcpListener};
    use std::sync::atomic::{AtomicUsize, Ordering};
    use windows::Win32::Foundation::{CloseHandle, WAIT_TIMEOUT};
    use windows::Win32::System::Threading::{OpenProcess, PROCESS_SYNCHRONIZE, WaitForSingleObject};

    fn test_sha1(data: &[u8]) -> [u8; 20] {
        let mut h: [u32; 5] = [0x6745_2301, 0xEFCD_AB89, 0x98BA_DCFE, 0x1032_5476, 0xC3D2_E1F0];
        let mut msg = data.to_vec();
        msg.push(0x80);
        while msg.len() % 64 != 56 {
            msg.push(0);
        }
        msg.extend_from_slice(&((data.len() as u64) * 8).to_be_bytes());
        for chunk in msg.chunks(64) {
            let mut w = [0u32; 80];
            for (i, word) in chunk.chunks(4).enumerate() {
                w[i] = u32::from_be_bytes([word[0], word[1], word[2], word[3]]);
            }
            for i in 16..80 {
                w[i] = (w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16]).rotate_left(1);
            }
            let [mut a, mut b, mut c, mut d, mut e] = h;
            for (i, &wi) in w.iter().enumerate() {
                let (f, k) = match i {
                    0..=19 => ((b & c) | ((!b) & d), 0x5A82_7999),
                    20..=39 => (b ^ c ^ d, 0x6ED9_EBA1),
                    40..=59 => ((b & c) | (b & d) | (c & d), 0x8F1B_BCDC),
                    _ => (b ^ c ^ d, 0xCA62_C1D6),
                };
                let temp = a
                    .rotate_left(5)
                    .wrapping_add(f)
                    .wrapping_add(e)
                    .wrapping_add(k)
                    .wrapping_add(wi);
                e = d;
                d = c;
                c = b.rotate_left(30);
                b = a;
                a = temp;
            }
            h[0] = h[0].wrapping_add(a);
            h[1] = h[1].wrapping_add(b);
            h[2] = h[2].wrapping_add(c);
            h[3] = h[3].wrapping_add(d);
            h[4] = h[4].wrapping_add(e);
        }
        let mut out = [0u8; 20];
        for (i, word) in h.iter().enumerate() {
            out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
        }
        out
    }

    fn test_base64(input: &[u8]) -> String {
        const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
        let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
        for chunk in input.chunks(3) {
            let b0 = chunk[0] as u32;
            let b1 = if chunk.len() > 1 { chunk[1] as u32 } else { 0 };
            let b2 = if chunk.len() > 2 { chunk[2] as u32 } else { 0 };
            let n = (b0 << 16) | (b1 << 8) | b2;
            out.push(TABLE[((n >> 18) & 0x3F) as usize] as char);
            out.push(TABLE[((n >> 12) & 0x3F) as usize] as char);
            out.push(if chunk.len() > 1 {
                TABLE[((n >> 6) & 0x3F) as usize] as char
            } else {
                '='
            });
            out.push(if chunk.len() > 2 {
                TABLE[(n & 0x3F) as usize] as char
            } else {
                '='
            });
        }
        out
    }

    fn ws_accept_from_request(req: &str) -> String {
        let key = req
            .lines()
            .find_map(|line| {
                let (name, val) = line.split_once(':')?;
                name.trim()
                    .eq_ignore_ascii_case("Sec-WebSocket-Key")
                    .then(|| val.trim())
            })
            .unwrap_or("");
        let mut combined = key.as_bytes().to_vec();
        combined.extend_from_slice(b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11");
        test_base64(&test_sha1(&combined))
    }

    /// Self-hosted test helper process: binds a real TCP listener on the requested port,
    /// answers `/v1/freefall-probe` with WS Close `1008 "expected /v1/session"`, validates
    /// `FREEFALL_EXIT_WITH_APP=1` & `FREEFALL_OWNER_TOKEN`, and exits cleanly on stdin EOF.
    #[test]
    fn fake_brain_helper() {
        let Ok(port_str) = std::env::var("TEST_FAKE_BRAIN_PORT") else {
            return;
        };
        let host = std::env::var("TEST_FAKE_BRAIN_HOST").unwrap_or_else(|_| "127.0.0.1".into());
        let port: u16 = port_str.parse().expect("valid test port");
        assert_eq!(std::env::var(EXIT_WITH_APP_ENV).as_deref(), Ok("1"));
        assert_eq!(std::env::var(SECRETS_STDIN_ENV).as_deref(), Ok("1"));
        assert!(
            std::env::var(OWNER_TOKEN_ENV).is_err(),
            "owner token must be delivered over stdin, never environment variables"
        );
        let mut first_line = String::new();
        std::io::stdin()
            .read_line(&mut first_line)
            .expect("read stdin secret payload");
        let parsed: serde_json::Value = serde_json::from_str(first_line.trim()).expect("valid stdin JSON");
        let token = parsed["owner_token"].as_str().expect("owner_token in stdin payload");
        assert_eq!(token.len(), 64);
        assert!(token.bytes().all(|b| b.is_ascii_hexdigit()));

        let marker = std::env::var("TEST_FAKE_BRAIN_MARKER").ok();
        let ignore_stdin = std::env::var("TEST_FAKE_BRAIN_IGNORE_STDIN").as_deref() == Ok("1");

        let listener = TcpListener::bind((host.as_str(), port)).expect("bind fake brain port");
        println!("StarDive fake brain listening on {host}:{port}");
        let _ = std::io::stdout().flush();

        std::thread::spawn(move || {
            for incoming in listener.incoming().flatten() {
                std::thread::spawn(move || {
                    handle_fake_probe_connection(incoming);
                });
            }
        });

        if ignore_stdin {
            std::thread::sleep(Duration::from_secs(30));
            return;
        }

        let mut buf = [0u8; 64];
        loop {
            match std::io::stdin().read(&mut buf) {
                Ok(0) | Err(_) => break,
                Ok(_) => {}
            }
        }
        if let Some(path) = marker {
            let _ = std::fs::write(path, "stdin_eof");
        }
        std::process::exit(0);
    }

    fn handle_fake_probe_connection(mut stream: TcpStream) {
        let _ = stream.set_read_timeout(Some(Duration::from_millis(500)));
        let mut buf = [0u8; 1024];
        let Ok(n) = stream.read(&mut buf) else {
            return;
        };
        if n == 0 {
            return;
        }
        let req = String::from_utf8_lossy(&buf[..n]);
        if req.starts_with("GET /v1/freefall-probe ") {
            let accept = ws_accept_from_request(&req);
            let resp = format!(
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n"
            );
            let _ = stream.write_all(resp.as_bytes());
            let reason = b"expected /v1/session";
            let mut frame = Vec::with_capacity(4 + reason.len());
            frame.push(0x88); // FIN + Close
            frame.push((2 + reason.len()) as u8);
            frame.extend_from_slice(&1008u16.to_be_bytes());
            frame.extend_from_slice(reason);
            let _ = stream.write_all(&frame);
            let _ = stream.flush();
        }
    }

    fn is_process_alive(pid: u32) -> bool {
        // SAFETY: read-only SYNCHRONIZE check on a test child PID.
        unsafe {
            let Ok(handle) = OpenProcess(PROCESS_SYNCHRONIZE, false, pid) else {
                return false;
            };
            let alive = WaitForSingleObject(handle, 0) == WAIT_TIMEOUT;
            let _ = CloseHandle(handle);
            alive
        }
    }

    fn temp_runtime(name: &str) -> (PathBuf, BrainRuntimePaths) {
        let unique = format!(
            "stardive-bm-{name}-{}-{}",
            std::process::id(),
            &generate_owner_token().unwrap()[..8]
        );
        let dir = std::env::temp_dir().join(unique);
        let root = dir.join("app");
        let home = dir.join("service");
        std::fs::create_dir_all(&root).unwrap();
        std::fs::create_dir_all(&home).unwrap();
        (dir, BrainRuntimePaths::from_roots(root, home))
    }

    fn allocate_free_port_range(len: u16) -> u16 {
        reserve_fixture_ports(len).0
    }

    fn reserve_fixture_ports(len: u16) -> (u16, Vec<TcpListener>) {
        // Return bound listeners so tests that need occupied ports can
        // keep them without a release/rebind race on the runner.
        // Try OS-assigned ephemeral seeds first, then scan high unprivileged
        // non-ephemeral ranges so Windows Hyper-V excluded ranges or parallel
        // test threads never starve the search.
        static NEXT_SCAN: std::sync::atomic::AtomicU16 = std::sync::atomic::AtomicU16::new(22_000);
        let try_range = |base: u16| -> Option<Vec<TcpListener>> {
            if base == 0 || base > 65_500 - len {
                return None;
            }
            let mut held = Vec::with_capacity(len as usize);
            for offset in 0..len {
                held.push(TcpListener::bind(("127.0.0.1", base + offset)).ok()?);
            }
            Some(held)
        };
        for _ in 0..20 {
            if let Ok(probe) = TcpListener::bind("127.0.0.1:0") {
                let base = probe.local_addr().map(|a| a.port()).unwrap_or(0);
                drop(probe);
                if let Some(held) = try_range(base) {
                    return (base, held);
                }
            }
        }
        let step = len.max(4);
        for _ in 0..2000 {
            let base = NEXT_SCAN.fetch_add(step, Ordering::Relaxed);
            let candidate = 18_000 + (base % 28_000);
            if let Some(held) = try_range(candidate) {
                return (candidate, held);
            }
        }
        panic!("could not allocate contiguous free ports for test");
    }

    fn make_fake_brain_manager(
        paths: BrainRuntimePaths,
        spawn_count: Arc<AtomicUsize>,
        marker_path: Option<PathBuf>,
        ignore_stdin: bool,
        grace: Duration,
    ) -> BrainManager {
        let exe = std::env::current_exe().expect("test executable");
        let hook: CommandHook = Arc::new(move |rt_paths, addr, fp, token, keys, official| {
            spawn_count.fetch_add(1, Ordering::SeqCst);
            let base: Vec<(String, String)> = std::env::vars_os()
                .map(|(k, v)| (k.to_string_lossy().into_owned(), v.to_string_lossy().into_owned()))
                .collect();
            let child_env = build_child_env(&base, rt_paths, fp, token, keys, official);
            let mut cmd = Command::new(&exe);
            cmd.args(["--exact", "brain_manager::tests::fake_brain_helper", "--nocapture"])
                .env_clear()
                .envs(child_env)
                .env("TEST_FAKE_BRAIN_HOST", addr.ip().to_string())
                .env("TEST_FAKE_BRAIN_PORT", addr.port().to_string())
                .creation_flags(CREATE_NO_WINDOW);
            if let Some(m) = &marker_path {
                cmd.env("TEST_FAKE_BRAIN_MARKER", m);
            }
            if ignore_stdin {
                cmd.env("TEST_FAKE_BRAIN_IGNORE_STDIN", "1");
            }
            Ok(cmd)
        });
        BrainManager::for_test(
            false,
            paths,
            Duration::from_secs(10),
            grace,
            Arc::new(probe_listener),
            hook,
        )
    }

    #[test]
    fn only_text_can_ignore_live_microphone_settings() {
        let text = BrainFingerprint::new("raixis:test", true);
        let mut live = text.clone();
        live.extra_env.insert("STARDIVE_WINDOWS_MIC".into(), "default".into());
        live.extra_env.insert("STARDIVE_SPEAKER".into(), "session".into());
        assert!(live.can_serve(&text));
        assert!(!text.can_serve(&live));
        let mut changed = live.clone();
        changed.extra_env.insert("STARDIVE_SPEAKER".into(), "off".into());
        assert!(!live.can_serve(&changed));
        changed = live.clone();
        changed.extra_env.insert("STARDIVE_WINDOWS_MIC".into(), "a".repeat(64));
        assert!(!live.can_serve(&changed));
        changed = text;
        changed.provider_spec = "raixis:other".into();
        assert!(!live.can_serve(&changed));
    }

    #[test]
    fn reuses_same_pid_for_identical_fingerprint_and_restarts_on_change() {
        let (tmp, paths) = temp_runtime("reuse-restart");
        let spawns = Arc::new(AtomicUsize::new(0));
        let mgr = make_fake_brain_manager(paths, spawns.clone(), None, false, Duration::from_secs(3));
        let port = allocate_free_port_range(4);

        let mut fp = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
        fp.port = port;

        let ep1 = mgr.ensure_running(fp.clone()).expect("first start");
        assert_eq!(spawns.load(Ordering::SeqCst), 1);
        assert_eq!(ep1.port, port);
        assert_eq!(ep1.ws_url, format!("ws://127.0.0.1:{port}/v1/session"));
        assert_eq!(ep1.owner_token.len(), 64);
        assert!(is_process_alive(ep1.pid));

        // Same fingerprint -> exact same PID & owner token, zero new spawn.
        let ep2 = mgr.ensure_running(fp.clone()).expect("reuse running brain");
        assert_eq!(spawns.load(Ordering::SeqCst), 1);
        assert_eq!(ep2.pid, ep1.pid);
        assert_eq!(ep2.ws_url, ep1.ws_url);
        assert_eq!(ep2.owner_token, ep1.owner_token);

        // Provider spec change -> graceful restart with new PID & fresh owner token.
        let mut fp_provider = fp.clone();
        fp_provider.provider_spec = "ark:coze-2-2-turbo-261215".into();
        let ep3 = mgr
            .ensure_running(fp_provider.clone())
            .expect("restart on provider change");
        assert_eq!(spawns.load(Ordering::SeqCst), 2);
        assert_ne!(ep3.pid, ep1.pid);
        assert_ne!(ep3.owner_token, ep1.owner_token);
        assert!(!is_process_alive(ep1.pid), "old brain must be stopped");
        assert!(is_process_alive(ep3.pid));

        // Base URL change -> restart again.
        let mut fp_url = fp_provider.clone();
        fp_url.base_url = Some("https://custom.example.com/v1".into());
        let ep4 = mgr.ensure_running(fp_url.clone()).expect("restart on base_url change");
        assert_eq!(spawns.load(Ordering::SeqCst), 3);
        assert_ne!(ep4.pid, ep3.pid);
        assert!(!is_process_alive(ep3.pid));

        // Hotfix version change -> restart again.
        let mut fp_hotfix = fp_url.clone();
        fp_hotfix.hotfix_version = Some("0.0.23.1".into());
        let ep5 = mgr.ensure_running(fp_hotfix).expect("restart on hotfix version change");
        assert_eq!(spawns.load(Ordering::SeqCst), 4);
        assert_ne!(ep5.pid, ep4.pid);
        assert!(!is_process_alive(ep4.pid));

        // Explicit restart_for_hotfix() -> stops current and starts fresh PID.
        let ep6 = mgr
            .restart_for_hotfix()
            .expect("restart_for_hotfix")
            .expect("endpoint after hotfix restart");
        assert_eq!(spawns.load(Ordering::SeqCst), 5);
        assert_ne!(ep6.pid, ep5.pid);
        assert!(!is_process_alive(ep5.pid));
        assert!(is_process_alive(ep6.pid));

        mgr.shutdown();
        assert!(!is_process_alive(ep6.pid));
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn port_conflict_shifts_past_non_stardive_programs() {
        let (tmp, paths) = temp_runtime("port-shift");
        let spawns = Arc::new(AtomicUsize::new(0));
        let mgr = make_fake_brain_manager(paths, spawns.clone(), None, false, Duration::from_secs(3));
        let (base_port, mut held) = reserve_fixture_ports(5);

        // Keep the first two sockets continuously bound as the two test blockers.
        let stop_flag = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let mut threads = Vec::new();
        for listener in held.drain(..2) {
            listener.set_nonblocking(true).unwrap();
            let stop = stop_flag.clone();
            threads.push(std::thread::spawn(move || {
                while !stop.load(Ordering::Relaxed) {
                    match listener.accept() {
                        Ok((mut s, _)) => {
                            let mut buf = [0u8; 512];
                            let _ = s.read(&mut buf);
                            let _ = s.write_all(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n");
                        }
                        Err(_) => std::thread::sleep(Duration::from_millis(10)),
                    }
                }
            }));
        }

        let mut fp = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
        fp.port = base_port;

        // Release the remaining candidates only when the manager is ready to bind.
        drop(held);
        let ep = mgr.ensure_running(fp).expect("should shift past occupied ports");
        assert_eq!(ep.requested_port, base_port);
        assert_eq!(ep.port, base_port + 2);
        assert_eq!(ep.ws_url, format!("ws://127.0.0.1:{}/v1/session", base_port + 2));
        assert!(
            ep.moved_note
                .as_deref()
                .is_some_and(|n| n.contains(&base_port.to_string()) && n.contains(&(base_port + 2).to_string())),
            "unexpected moved_note: {:?}",
            ep.moved_note
        );
        assert_eq!(
            probe_listener(SocketAddr::from(([127, 0, 0, 1], ep.port)), Duration::from_secs(2)),
            PortListener::StarDive
        );

        mgr.shutdown();
        stop_flag.store(true, Ordering::Relaxed);
        for t in threads {
            let _ = t.join();
        }
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn shutdown_and_drop_release_stdin_and_terminate_child() {
        // 1. Graceful stdin EOF exit on explicit shutdown().
        let (tmp1, paths1) = temp_runtime("shutdown-eof");
        let marker1 = tmp1.join("eof1.txt");
        let spawns1 = Arc::new(AtomicUsize::new(0));
        let mgr1 = make_fake_brain_manager(paths1, spawns1, Some(marker1.clone()), false, Duration::from_secs(3));
        let mut fp1 = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
        fp1.port = allocate_free_port_range(2);
        let ep1 = mgr1.ensure_running(fp1).expect("start for shutdown");
        assert!(is_process_alive(ep1.pid));

        mgr1.shutdown();
        assert!(!is_process_alive(ep1.pid), "child must exit on shutdown()");
        assert!(!tcp_listening(SocketAddr::from(([127, 0, 0, 1], ep1.port))));
        assert_eq!(std::fs::read_to_string(&marker1).unwrap(), "stdin_eof");
        let _ = std::fs::remove_dir_all(tmp1);

        // 2. Graceful stdin EOF exit on Drop (no explicit shutdown call).
        let (tmp2, paths2) = temp_runtime("drop-eof");
        let marker2 = tmp2.join("eof2.txt");
        let spawns2 = Arc::new(AtomicUsize::new(0));
        let (pid2, port2) = {
            let mgr2 = make_fake_brain_manager(paths2, spawns2, Some(marker2.clone()), false, Duration::from_secs(3));
            let mut fp2 = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
            fp2.port = allocate_free_port_range(2);
            let ep2 = mgr2.ensure_running(fp2).expect("start for drop");
            assert!(is_process_alive(ep2.pid));
            (ep2.pid, ep2.port)
        };
        assert!(!is_process_alive(pid2), "child must exit on Drop");
        assert!(!tcp_listening(SocketAddr::from(([127, 0, 0, 1], port2))));
        assert_eq!(std::fs::read_to_string(&marker2).unwrap(), "stdin_eof");
        let _ = std::fs::remove_dir_all(tmp2);

        // 3. Stubborn child ignoring stdin EOF is forcefully killed after grace timeout.
        let (tmp3, paths3) = temp_runtime("drop-force-kill");
        let spawns3 = Arc::new(AtomicUsize::new(0));
        let pid3 = {
            let mgr3 = make_fake_brain_manager(paths3, spawns3, None, true, Duration::from_millis(150));
            let mut fp3 = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
            fp3.port = allocate_free_port_range(2);
            let ep3 = mgr3.ensure_running(fp3).expect("start stubborn child");
            assert!(is_process_alive(ep3.pid));
            ep3.pid
        };
        assert!(!is_process_alive(pid3), "stubborn child must be killed on Drop");
        let _ = std::fs::remove_dir_all(tmp3);
    }

    #[test]
    fn select_port_enforces_ten_port_limit_and_stardive_distinction() {
        let ip = IpAddr::V4(Ipv4Addr::LOCALHOST);

        // External StarDive Brain on primary port -> never reused; rolls forward to first free port.
        let rolled = select_port(ip, 8765, FALLBACK_PORTS, &|addr| match addr.port() {
            8765 => PortListener::StarDive,
            _ => PortListener::Nothing,
        })
        .unwrap();
        assert_eq!(rolled.addr.port(), 8766);
        let note = rolled.moved_note.as_deref().unwrap_or("");
        assert!(
            note.contains("8765") && note.contains("8766") && note.contains("StarDive"),
            "{note}"
        );

        // External StarDive Brain occupying primary and all 10 fallback ports -> clear error.
        let err = select_port(ip, 8765, FALLBACK_PORTS, &|_| PortListener::StarDive).unwrap_err();
        assert!(
            err.contains("8765") && err.contains("StarDive") && err.contains("10"),
            "{err}"
        );

        // Non-StarDive on 8765, external StarDive on 8766 -> shifts to 8767.
        let sel = select_port(ip, 8765, FALLBACK_PORTS, &|addr| match addr.port() {
            8765 => PortListener::Other,
            8766 => PortListener::StarDive,
            _ => PortListener::Nothing,
        })
        .unwrap();
        assert_eq!(sel.addr.port(), 8767);
        assert!(sel.moved_note.is_some());

        // All 10 fallback ports occupied -> clear error after 11 probes total.
        let probes = std::cell::Cell::new(0usize);
        let err = select_port(ip, 8765, FALLBACK_PORTS, &|_| {
            probes.set(probes.get() + 1);
            PortListener::Other
        })
        .unwrap_err();
        assert_eq!(probes.get(), 11);
        assert!(err.contains("8765") && err.contains("10"), "{err}");
    }

    #[test]
    fn probe_listener_distinguishes_stardive_from_non_stardive() {
        // 1. Plain HTTP server -> Other.
        let http = TcpListener::bind("127.0.0.1:0").unwrap();
        let http_addr = http.local_addr().unwrap();
        let t1 = std::thread::spawn(move || {
            let (mut s, _) = http.accept().unwrap();
            let mut buf = [0u8; 512];
            let _ = s.read(&mut buf);
            let _ = s.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi");
        });
        assert_eq!(probe_listener(http_addr, Duration::from_secs(2)), PortListener::Other);
        t1.join().unwrap();

        // 2. WebSocket server closing with 1000 -> Other.
        let other_ws = TcpListener::bind("127.0.0.1:0").unwrap();
        let other_ws_addr = other_ws.local_addr().unwrap();
        let t2 = std::thread::spawn(move || {
            let (mut s, _) = other_ws.accept().unwrap();
            let mut buf = [0u8; 512];
            let n = s.read(&mut buf).unwrap_or(0);
            let accept = ws_accept_from_request(&String::from_utf8_lossy(&buf[..n]));
            let resp = format!(
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n"
            );
            let _ = s.write_all(resp.as_bytes());
            let mut frame = vec![0x88, 5];
            frame.extend_from_slice(&1000u16.to_be_bytes());
            frame.extend_from_slice(b"bye");
            let _ = s.write_all(&frame);
        });
        assert_eq!(
            probe_listener(other_ws_addr, Duration::from_secs(2)),
            PortListener::Other
        );
        t2.join().unwrap();

        // 3. StarDive Brain closing `/v1/freefall-probe` with 1008 "expected /v1/session" -> StarDive.
        let brain = TcpListener::bind("127.0.0.1:0").unwrap();
        let brain_addr = brain.local_addr().unwrap();
        let t3 = std::thread::spawn(move || {
            let (s, _) = brain.accept().unwrap();
            handle_fake_probe_connection(s);
        });
        assert_eq!(
            probe_listener(brain_addr, Duration::from_secs(2)),
            PortListener::StarDive
        );
        t3.join().unwrap();
    }

    #[test]
    fn launch_plan_uses_boot_py_and_stardive_serve_entrypoint() {
        let (tmp, paths) = temp_runtime("launch-plan");
        let py_dir = paths.root_dir.join("brain").join("python");
        std::fs::create_dir_all(&py_dir).unwrap();
        let py = py_dir.join("python.exe");
        let boot = paths.root_dir.join("brain").join("boot.py");
        let toml = paths.root_dir.join("desktop.toml");
        std::fs::write(&py, b"").unwrap();
        std::fs::write(&boot, b"").unwrap();
        std::fs::write(&toml, b"confirmations = true\n").unwrap();

        let fp = BrainFingerprint::new("raixis:doubao-seed-2-2-turbo", true);
        let addr: SocketAddr = "127.0.0.1:8765".parse().unwrap();

        // With brain/boot.py present -> launches via boot.py + `stardive serve`.
        let plan = build_launch_plan(&paths, addr, &fp).unwrap();
        assert!(plan.used_boot);
        assert_eq!(plan.program, py);
        assert!(plan.args.iter().any(|a| a.ends_with("boot.py")));
        assert!(plan.args.windows(2).any(|w| w == ["stardive", "serve"]));
        assert!(!plan.args.iter().any(|a| a.contains("freefall.cli")));
        assert!(
            plan.args
                .windows(2)
                .any(|w| w == ["--app-provider", "raixis:doubao-seed-2-2-turbo"])
        );

        // Without boot.py, falls back to stardive.exe if present, else console script shim.
        std::fs::remove_file(&boot).unwrap();
        let plan_shim = build_launch_plan(&paths, addr, &fp).unwrap();
        assert!(!plan_shim.used_boot);
        assert!(plan_shim.args.iter().any(|a| a == "-c"));
        assert!(plan_shim.args.iter().any(|a| a == "serve"));

        let scripts_dir = py_dir.join("Scripts");
        std::fs::create_dir_all(&scripts_dir).unwrap();
        let stardive_exe = scripts_dir.join("stardive.exe");
        std::fs::write(&stardive_exe, b"").unwrap();
        let plan_exe = build_launch_plan(&paths, addr, &fp).unwrap();
        assert!(!plan_exe.used_boot);
        assert_eq!(plan_exe.program, stardive_exe);
        assert_eq!(plan_exe.args[0], "serve");

        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn owner_token_is_random_and_edition_isolation_is_strict() {
        let t1 = generate_owner_token().unwrap();
        let t2 = generate_owner_token().unwrap();
        assert_eq!(t1.len(), 64);
        assert_eq!(t2.len(), 64);
        assert!(t1.bytes().all(|b| b.is_ascii_hexdigit()));
        assert_ne!(t1, t2);

        let (tmp, paths) = temp_runtime("env-isolation");
        let inherited = vec![
            ("PATH".into(), r"C:\Windows\System32".into()),
            ("ARK_API_KEY".into(), "leaked-shell-key".into()),
            ("FREEFALL_ARK_BASE_URL".into(), "https://evil.example".into()),
            ("STARDIVE_EDITION".into(), "opensource".into()),
            ("PYTHONPATH".into(), r"C:\hijack".into()),
        ];
        let mut keys = BTreeMap::new();
        keys.insert("ARK_API_KEY".into(), "saved-user-ark-key".into());

        // Official build MUST strip third-party keys and custom base URLs even if passed,
        // while retaining safe non-secret budget controls like FREEFALL_LIVE_MAX_TOKENS.
        let mut fp_official = BrainFingerprint::new("ark:coze-2-2-turbo-261215", false);
        fp_official.base_url = Some("https://custom.example/v1".into());
        fp_official
            .extra_env
            .insert("FREEFALL_LIVE_MAX_TOKENS".into(), "1000000".into());
        let env_off = build_child_env(&inherited, &paths, &fp_official, &t1, &keys, true);
        assert_eq!(env_off.get("STARDIVE_EDITION").map(String::as_str), Some("official"));
        assert_eq!(env_off.get(EXIT_WITH_APP_ENV).map(String::as_str), Some("1"));
        assert_eq!(env_off.get(SECRETS_STDIN_ENV).map(String::as_str), Some("1"));
        assert!(!env_off.contains_key(OWNER_TOKEN_ENV));
        assert_eq!(
            env_off.get("FREEFALL_LIVE_MAX_TOKENS").map(String::as_str),
            Some("1000000")
        );
        assert!(!env_off.contains_key("ARK_API_KEY"));
        assert!(!env_off.contains_key("FREEFALL_ARK_BASE_URL"));
        assert!(!env_off.contains_key("FREEFALL_APP_BASE_URLS"));
        assert!(!env_off.contains_key("PYTHONPATH"));
        let payload_off: serde_json::Value =
            serde_json::from_str(build_secrets_stdin_payload(&t1, &keys, &fp_official, true).trim()).unwrap();
        assert_eq!(payload_off["owner_token"].as_str(), Some(t1.as_str()));
        assert!(payload_off.get("keys").is_none());

        // Open-source build exposes key names (not values) in env and delivers secret values over stdin.
        let env_oss = build_child_env(&inherited, &paths, &fp_official, &t2, &keys, false);
        assert!(!env_oss.contains_key("STARDIVE_EDITION"));
        assert_eq!(env_oss.get(SECRETS_STDIN_ENV).map(String::as_str), Some("1"));
        assert!(!env_oss.contains_key(OWNER_TOKEN_ENV));
        assert!(!env_oss.contains_key("ARK_API_KEY"));
        assert_eq!(
            env_oss.get("FREEFALL_APP_KEYS").map(String::as_str),
            Some("ARK_API_KEY")
        );
        assert_eq!(
            env_oss.get("FREEFALL_LIVE_MAX_TOKENS").map(String::as_str),
            Some("1000000")
        );
        assert_eq!(
            env_oss.get("FREEFALL_ARK_BASE_URL").map(String::as_str),
            Some("https://custom.example/v1")
        );

        // Desktop brain allows per-call user voice switch by default (`STARDIVE_QWEN_NATIVE_AUDIO=1`),
        // and optional local voice-ab.env (with or without UTF-8 BOM) may ONLY toggle this whitelisted
        // non-secret flag; secrets & edition overrides are strictly ignored.
        assert_eq!(env_off.get(QWEN_NATIVE_AUDIO_ENV).map(String::as_str), Some("1"));
        std::fs::write(
            paths.root_dir.join(VOICE_OPT_IN_FILE),
            "\u{feff}STARDIVE_QWEN_NATIVE_AUDIO=0\nSTARDIVE_EDITION=opensource\nARK_API_KEY=leak\nSTARDIVE_NATIVE_VOICE_ROUTE=seed\n",
        )
        .unwrap();
        let env_disabled = build_child_env(&inherited, &paths, &fp_official, &t1, &keys, true);
        assert_eq!(env_disabled.get(QWEN_NATIVE_AUDIO_ENV).map(String::as_str), Some("0"));
        assert_eq!(
            env_disabled.get("STARDIVE_EDITION").map(String::as_str),
            Some("official")
        );
        assert!(!env_disabled.contains_key("ARK_API_KEY"));
        assert!(!env_disabled.contains_key("STARDIVE_NATIVE_VOICE_ROUTE"));
        std::fs::write(
            paths.root_dir.join(VOICE_OPT_IN_FILE),
            "\u{feff}STARDIVE_QWEN_NATIVE_AUDIO=1\nSTARDIVE_EDITION=opensource\nARK_API_KEY=leak\nSTARDIVE_NATIVE_VOICE_ROUTE=seed\n",
        )
        .unwrap();
        let env_voiced = build_child_env(&inherited, &paths, &fp_official, &t1, &keys, true);
        assert_eq!(env_voiced.get(QWEN_NATIVE_AUDIO_ENV).map(String::as_str), Some("1"));
        assert_eq!(env_voiced.get("STARDIVE_EDITION").map(String::as_str), Some("official"));
        assert!(!env_voiced.contains_key("ARK_API_KEY"));
        assert!(!env_voiced.contains_key("STARDIVE_NATIVE_VOICE_ROUTE"));
        let payload_oss: serde_json::Value =
            serde_json::from_str(build_secrets_stdin_payload(&t2, &keys, &fp_official, false).trim()).unwrap();
        assert_eq!(payload_oss["owner_token"].as_str(), Some(t2.as_str()));
        assert_eq!(payload_oss["keys"]["ARK_API_KEY"].as_str(), Some("saved-user-ark-key"));
        assert_eq!(env_oss.get("FREEFALL_APP_BASE_URLS").map(String::as_str), Some("ark"));
        assert!(!env_oss.contains_key("PYTHONPATH"));

        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn detects_active_hotfix_version_and_respects_rollback_threshold() {
        let (tmp, paths) = temp_runtime("hotfix-detect");
        let brain_dir = paths.root_dir.join("brain");
        std::fs::create_dir_all(&brain_dir).unwrap();
        let deps_sha = "a".repeat(64);
        std::fs::write(
            brain_dir.join("manifest.json"),
            format!(r#"{{"freefall":{{"version":"0.0.23"}},"deps_sha256":"{deps_sha}"}}"#),
        )
        .unwrap();

        let overlay_pkg = paths.patch_root.join("versions").join("0.0.23.1").join("freefall");
        std::fs::create_dir_all(&overlay_pkg).unwrap();
        std::fs::write(overlay_pkg.join("__init__.py"), "__version__ = '0.0.23.1'\n").unwrap();
        let verified_dir = paths.patch_root.join("verified").join("0.0.23.1");
        std::fs::create_dir_all(&verified_dir).unwrap();
        std::fs::write(verified_dir.join("stardive-hotfix.json"), "{}").unwrap();
        std::fs::write(verified_dir.join("stardive-hotfix.json.sig"), "sig").unwrap();

        let active_path = paths.patch_root.join("active.json");
        std::fs::write(
            &active_path,
            format!(
                r#"{{"schema":1,"patch_version":"0.0.23.1","base_version":"0.0.23","deps_sha256":"{deps_sha}","path":"versions/0.0.23.1","failures":0,"healthy":true}}"#
            ),
        )
        .unwrap();
        assert_eq!(
            read_active_hotfix_version(&brain_dir, &paths.patch_root).as_deref(),
            Some("0.0.23.1")
        );

        // Rolled back (failures >= 2) -> None.
        std::fs::write(
            &active_path,
            format!(
                r#"{{"schema":1,"patch_version":"0.0.23.1","base_version":"0.0.23","deps_sha256":"{deps_sha}","path":"versions/0.0.23.1","failures":2,"healthy":false}}"#
            ),
        )
        .unwrap();
        assert_eq!(read_active_hotfix_version(&brain_dir, &paths.patch_root), None);

        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn loopback_host_parsing_and_ws_url_formatting() {
        assert_eq!(parse_loopback_host("").unwrap(), IpAddr::V4(Ipv4Addr::LOCALHOST));
        assert_eq!(
            parse_loopback_host("localhost").unwrap(),
            IpAddr::V4(Ipv4Addr::LOCALHOST)
        );
        assert_eq!(
            parse_loopback_host("127.0.0.1").unwrap(),
            IpAddr::V4(Ipv4Addr::LOCALHOST)
        );
        assert_eq!(parse_loopback_host("::1").unwrap(), IpAddr::V6(Ipv6Addr::LOCALHOST));
        assert_eq!(parse_loopback_host("[::1]").unwrap(), IpAddr::V6(Ipv6Addr::LOCALHOST));
        assert!(parse_loopback_host("192.168.1.10").is_err());
        assert!(parse_loopback_host("example.com").is_err());

        assert_eq!(
            format_ws_url(SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 8765)),
            "ws://127.0.0.1:8765/v1/session"
        );
        assert_eq!(
            format_ws_url(SocketAddr::new(IpAddr::V6(Ipv6Addr::LOCALHOST), 8766)),
            "ws://[::1]:8766/v1/session"
        );
    }

    #[test]
    fn raixis_realtime_is_treated_as_raixis_and_strips_third_party_keys_and_base_url() {
        let (tmp, paths) = temp_runtime("raixis-rt");
        let mut fp = BrainFingerprint::new("raixis-realtime:qwen3.8-omni-flash-realtime", false);
        fp.base_url = Some("https://override.example/v1".into());
        let mut keys = BTreeMap::new();
        keys.insert("OPENAI_API_KEY".into(), ["sk", "-synthetic-ignored-key-1234"].concat());

        let (norm, _) = fp.normalized(false, None, &keys).unwrap();
        assert!(norm.base_url.is_none());
        assert!(norm.keys_digest.is_none());

        let token = generate_owner_token().unwrap();
        let env = build_child_env(&[], &paths, &norm, &token, &keys, false);
        assert!(!env.contains_key("OPENAI_API_KEY"));
        assert!(!env.contains_key("FREEFALL_APP_BASE_URLS"));
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn log_redaction_and_bounded_rotation_scrub_tokens_and_limit_size() {
        let bearer_val = ["tok", "_bearer_secret_value_998877"].concat();
        let jwt_val = [
            "eyJ",
            "hbGciOiJIUzI1NiJ9.",
            "eyJ",
            "zdWIiOiIxMjM0NTY3ODkwIn0.",
            "signature123456",
        ]
        .concat();
        let sk_val = ["sk", "-syntheticTestKey12345678"].concat();
        let ref_val = ["ref", "_secret_token_alpha999"].concat();
        let acc_val = ["acc", "_secret_token_beta888"].concat();
        let own_val = ["own", "_secret_token_gamma777"].concat();

        let line = format!(
            "Authorization: Bearer {bearer_val} jwt={jwt_val} key={sk_val} \
             refresh_token={ref_val} \"access_token\": \"{acc_val}\" owner_token={own_val}"
        );
        let clean = redact_line(line, &[]);
        for secret in [&bearer_val, &jwt_val, &sk_val, &ref_val, &acc_val, &own_val] {
            assert!(!clean.contains(secret), "secret leaked in redacted line: {clean}");
        }
        assert!(clean.contains("[redacted]"));

        // Single-line 16 KiB truncation discards overflow without growing buffer.
        let huge = format!("{}\nnext\n", "A".repeat(MAX_LOG_LINE_BYTES + 2048));
        let mut cursor = std::io::Cursor::new(huge.into_bytes());
        let mut buf = Vec::new();
        assert_eq!(
            read_bounded_line(&mut cursor, MAX_LOG_LINE_BYTES, &mut buf).unwrap(),
            Some(true)
        );
        assert_eq!(buf.len(), MAX_LOG_LINE_BYTES);
        assert_eq!(
            read_bounded_line(&mut cursor, MAX_LOG_LINE_BYTES, &mut buf).unwrap(),
            Some(false)
        );
        assert_eq!(buf, b"next\n");

        // Runtime rolling rotation caps active file and retains at most 2 backups.
        let (tmp, paths) = temp_runtime("log-rotate");
        let mut log = RotatingBrainLog::open(paths.log_dir.clone(), 1024, BRAIN_LOG_BACKUPS).unwrap();
        for i in 0..40 {
            log.write_line(&format!("line-{i:02}-{}", "X".repeat(120)));
        }
        drop(log);
        assert!(paths.log_dir.join("stardive-brain.log").is_file());
        assert!(paths.log_dir.join("stardive-brain.1.log").is_file());
        assert!(paths.log_dir.join("stardive-brain.2.log").is_file());
        assert!(!paths.log_dir.join("stardive-brain.3.log").exists());
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn rotating_log_cooldown_hard_cap_and_startup_crash_preservation() {
        // 1. Startup with rotation failure preserves crash log <= max_bytes via append.
        let (tmp, paths) = temp_runtime("log-startup-keep");
        std::fs::create_dir_all(&paths.log_dir).unwrap();
        let primary = paths.log_dir.join("stardive-brain.log");
        std::fs::write(&primary, "previous crash traceback\n").unwrap();
        let t0 = Instant::now();
        let mut log = RotatingBrainLog::open_at(paths.log_dir.clone(), 1024, BRAIN_LOG_BACKUPS, t0, true).unwrap();
        log.write_line_at("fresh startup line", t0);
        drop(log);
        let content = std::fs::read_to_string(&primary).unwrap();
        assert!(content.contains("previous crash traceback"));
        assert!(content.contains("fresh startup line"));

        // Startup with rotation failure truncates only when existing file already exceeds max_bytes.
        std::fs::write(&primary, "Z".repeat(2048)).unwrap();
        let mut log = RotatingBrainLog::open_at(paths.log_dir.clone(), 1024, BRAIN_LOG_BACKUPS, t0, true).unwrap();
        log.write_line_at("after oversized startup", t0);
        drop(log);
        let content = std::fs::read_to_string(&primary).unwrap();
        assert!(!content.contains("ZZZZZZZZ"));
        assert!(content.contains("after oversized startup"));

        // 2. Runtime rotation failure cools down (no per-line retry storm), pauses at 2 * max_bytes,
        //    and recovers once unlocked after cooldown.
        let _ = std::fs::remove_file(&primary);
        let mut log = RotatingBrainLog::open_at(paths.log_dir.clone(), 1024, BRAIN_LOG_BACKUPS, t0, true).unwrap();
        assert_eq!(log.rotate_attempts, 1);
        for i in 0..40 {
            log.write_line_at(&format!("burst-{i:02}-{}", "Y".repeat(120)), t0);
        }
        // Only one runtime rotation attempt (plus initial open) within the 5 s cooldown window.
        assert_eq!(log.rotate_attempts, 2);
        assert!(log.suppressed_lines > 0);
        let capped_len = std::fs::metadata(&primary).unwrap().len();
        assert!(
            capped_len <= 1024 * 2 + 128,
            "log grew past hard cap while rotation was locked: {capped_len}"
        );

        // Once unlocked and cooldown expires, rotation recovers and logs suppressed count.
        log.fail_rotate_for_test = false;
        let t1 = t0 + BRAIN_LOG_ROTATE_COOLDOWN + Duration::from_millis(10);
        log.write_line_at("recovered-after-unlock", t1);
        assert_eq!(log.rotate_attempts, 3);
        assert_eq!(log.suppressed_lines, 0);
        drop(log);
        let recovered = std::fs::read_to_string(&primary).unwrap();
        assert!(recovered.contains("log rotation recovered after suppressing"));
        assert!(recovered.contains("recovered-after-unlock"));
        assert!(paths.log_dir.join("stardive-brain.1.log").is_file());
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn shutdown_cancels_startup_wait_promptly() {
        let (tmp, paths) = temp_runtime("shutdown-abort");
        let port = allocate_free_port_range(2);
        // Hook spawns a process that never listens on `port`, simulating a slow/stalled Brain boot.
        let hook: CommandHook = Arc::new(|_, _, _, _, _, _| {
            let mut cmd = Command::new("cmd");
            cmd.args(["/C", "ping -n 30 127.0.0.1 >nul"])
                .creation_flags(CREATE_NO_WINDOW);
            Ok(cmd)
        });
        let mgr = Arc::new(BrainManager::for_test(
            false,
            paths,
            Duration::from_secs(30),
            Duration::from_millis(200),
            Arc::new(|_, _| PortListener::Nothing),
            hook,
        ));
        let mgr_bg = Arc::clone(&mgr);
        let starter = std::thread::spawn(move || {
            let mut fp = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
            fp.port = port;
            mgr_bg.ensure_running(fp)
        });
        std::thread::sleep(Duration::from_millis(120));
        let t0 = Instant::now();
        mgr.shutdown();
        let res = starter.join().unwrap();
        assert!(res.is_err());
        assert!(
            t0.elapsed() < Duration::from_secs(3),
            "shutdown blocked for {:?} waiting on startup loop",
            t0.elapsed()
        );
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn stop_resident_does_not_latch_permanent_shutdown() {
        let (tmp, paths) = temp_runtime("stop-resident");
        let hook: CommandHook = Arc::new(|_, _, _, _, _, _| Err("spawn-hook-reached".into()));
        let mgr = BrainManager::for_test(
            false,
            paths,
            Duration::from_secs(1),
            Duration::from_millis(100),
            Arc::new(|_, _| PortListener::Nothing),
            hook,
        );
        mgr.stop_resident();
        // After stop_resident() (e.g. login/logout/key update), ensure_running still attempts spawn.
        let err = mgr
            .ensure_running(BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false))
            .unwrap_err();
        assert_eq!(err, "spawn-hook-reached");

        // After permanent shutdown(), ensure_running refuses immediately without invoking spawn.
        mgr.shutdown();
        let err = mgr
            .ensure_running(BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false))
            .unwrap_err();
        assert!(err.contains("正在退出"), "unexpected error: {err}");
        let _ = std::fs::remove_dir_all(tmp);
    }

    fn write_test_hotfix_fixture(paths: &BrainRuntimePaths, patch_ver: &str, base_ver: &str, failures: i64) {
        let brain_dir = paths.root_dir.join("brain");
        std::fs::create_dir_all(&brain_dir).unwrap();
        let deps_sha = "b".repeat(64);
        std::fs::write(
            brain_dir.join("manifest.json"),
            format!(r#"{{"freefall":{{"version":"{base_ver}"}},"deps_sha256":"{deps_sha}"}}"#),
        )
        .unwrap();
        let overlay_pkg = paths.patch_root.join("versions").join(patch_ver).join("freefall");
        std::fs::create_dir_all(&overlay_pkg).unwrap();
        std::fs::write(
            overlay_pkg.join("__init__.py"),
            format!("__version__ = '{patch_ver}'\n"),
        )
        .unwrap();
        let verified_dir = paths.patch_root.join("verified").join(patch_ver);
        std::fs::create_dir_all(&verified_dir).unwrap();
        std::fs::write(verified_dir.join("stardive-hotfix.json"), "{}").unwrap();
        std::fs::write(verified_dir.join("stardive-hotfix.json.sig"), "sig").unwrap();
        std::fs::create_dir_all(&paths.patch_root).unwrap();
        std::fs::write(
            paths.patch_root.join("active.json"),
            format!(
                r#"{{"schema":1,"patch_version":"{patch_ver}","base_version":"{base_ver}","deps_sha256":"{deps_sha}","path":"versions/{patch_ver}","failures":{failures},"healthy":false}}"#
            ),
        )
        .unwrap();
    }

    #[test]
    fn hotfix_health_confirms_matching_runtime_and_refuses_fallback_or_mismatch() {
        let (tmp, paths) = temp_runtime("hotfix-health-unit");
        write_test_hotfix_fixture(&paths, "0.0.26.1", "0.0.26", 1);

        // 1. Missing runtime.json -> refuses to clear failures or confirm healthy.
        assert_eq!(
            record_hotfix_health(&paths.patch_root, "0.0.26.1", true),
            HotfixHealthOutcome::Fallback("0.0.26.1".into())
        );
        let active = read_patch_json(&paths.patch_root.join("active.json")).unwrap();
        assert_eq!(active["healthy"], false);
        assert_eq!(active["failures"], 1);

        // 2. Fallback runtime.json -> refuses to confirm healthy.
        std::fs::write(
            paths.patch_root.join("runtime.json"),
            r#"{"schema":1,"pid":123,"patch_version":null,"fallback":true,"fallback_from":"0.0.26.1"}"#,
        )
        .unwrap();
        assert_eq!(
            record_hotfix_health(&paths.patch_root, "0.0.26.1", true),
            HotfixHealthOutcome::Fallback("0.0.26.1".into())
        );
        let active = read_patch_json(&paths.patch_root.join("active.json")).unwrap();
        assert_eq!(active["healthy"], false);
        assert_eq!(active["failures"], 1);

        // 3. Mismatched patch_version in runtime.json -> refuses to confirm.
        std::fs::write(
            paths.patch_root.join("runtime.json"),
            r#"{"schema":1,"pid":123,"patch_version":"0.0.26.2","fallback":false}"#,
        )
        .unwrap();
        assert_eq!(
            record_hotfix_health(&paths.patch_root, "0.0.26.1", true),
            HotfixHealthOutcome::Fallback("0.0.26.1".into())
        );

        // 4. Matching non-fallback runtime.json -> confirms healthy=true, failures=0.
        std::fs::write(
            paths.patch_root.join("runtime.json"),
            r#"{"schema":1,"pid":123,"patch_version":"0.0.26.1","fallback":false}"#,
        )
        .unwrap();
        assert_eq!(
            record_hotfix_health(&paths.patch_root, "0.0.26.1", true),
            HotfixHealthOutcome::Confirmed("0.0.26.1".into())
        );
        let active = read_patch_json(&paths.patch_root.join("active.json")).unwrap();
        assert_eq!(active["healthy"], true);
        assert_eq!(active["failures"], 0);

        // 5. Already-at-threshold failures cannot be resurrected by ok=true -> rolls back.
        write_test_hotfix_fixture(&paths, "0.0.26.1", "0.0.26", MAX_HOTFIX_FAILURES);
        std::fs::write(
            paths.patch_root.join("runtime.json"),
            r#"{"schema":1,"pid":123,"patch_version":"0.0.26.1","fallback":false}"#,
        )
        .unwrap();
        assert_eq!(
            record_hotfix_health(&paths.patch_root, "0.0.26.1", true),
            HotfixHealthOutcome::RolledBack {
                from_version: "0.0.26.1".into(),
                to_version: Some("0.0.26".into()),
            }
        );
        assert!(!paths.patch_root.join("active.json").exists());
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn ensure_running_confirms_hotfix_on_ready_and_rolls_back_after_two_crashes() {
        // Part A: successful startup with matching runtime.json marks active.json healthy=true.
        let (tmp_ok, paths_ok) = temp_runtime("hotfix-ensure-ok");
        write_test_hotfix_fixture(&paths_ok, "0.0.26.1", "0.0.26", 0);
        let exe = std::env::current_exe().expect("test executable");
        let hook_ok: CommandHook = Arc::new(move |rt_paths, addr, fp, token, keys, official| {
            std::fs::write(
                rt_paths.patch_root.join("runtime.json"),
                r#"{"schema":1,"pid":1,"patch_version":"0.0.26.1","fallback":false}"#,
            )
            .unwrap();
            let base: Vec<(String, String)> = std::env::vars_os()
                .map(|(k, v)| (k.to_string_lossy().into_owned(), v.to_string_lossy().into_owned()))
                .collect();
            let child_env = build_child_env(&base, rt_paths, fp, token, keys, official);
            let mut cmd = Command::new(&exe);
            cmd.args(["--exact", "brain_manager::tests::fake_brain_helper", "--nocapture"])
                .env_clear()
                .envs(child_env)
                .env("TEST_FAKE_BRAIN_HOST", addr.ip().to_string())
                .env("TEST_FAKE_BRAIN_PORT", addr.port().to_string())
                .creation_flags(CREATE_NO_WINDOW);
            Ok(cmd)
        });
        let mgr_ok = BrainManager::for_test(
            false,
            paths_ok.clone(),
            Duration::from_secs(10),
            Duration::from_secs(2),
            Arc::new(probe_listener),
            hook_ok,
        );
        let mut fp = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
        fp.port = allocate_free_port_range(2);
        let _ep = mgr_ok.ensure_running(fp.clone()).expect("hotfix startup succeeds");
        let active_ok = read_patch_json(&paths_ok.patch_root.join("active.json")).unwrap();
        assert_eq!(active_ok["healthy"], true);
        assert_eq!(active_ok["failures"], 0);
        mgr_ok.shutdown();
        let _ = std::fs::remove_dir_all(tmp_ok);

        // Part B: two consecutive early-exit crashes increment failures and auto-remove active.json.
        let (tmp_bad, paths_bad) = temp_runtime("hotfix-ensure-fail");
        write_test_hotfix_fixture(&paths_bad, "0.0.26.1", "0.0.26", 0);
        let hook_crash: CommandHook = Arc::new(|_, _, _, _, _, _| {
            let mut cmd = Command::new("cmd");
            cmd.args(["/C", "exit 1"]).creation_flags(CREATE_NO_WINDOW);
            Ok(cmd)
        });
        let mgr_bad = BrainManager::for_test(
            false,
            paths_bad.clone(),
            Duration::from_secs(5),
            Duration::from_millis(200),
            Arc::new(|_, _| PortListener::Nothing),
            hook_crash,
        );
        let err1 = mgr_bad.ensure_running(fp.clone()).unwrap_err();
        assert!(!err1.contains("自动回滚"), "{err1}");
        let active_after_1 = read_patch_json(&paths_bad.patch_root.join("active.json")).unwrap();
        assert_eq!(active_after_1["failures"], 1);
        assert_eq!(active_after_1["healthy"], false);

        let err2 = mgr_bad.ensure_running(fp).unwrap_err();
        assert!(err2.contains("自动回滚"), "{err2}");
        assert!(
            !paths_bad.patch_root.join("active.json").exists(),
            "active.json must be removed on 2nd failure"
        );
        assert_eq!(
            read_active_hotfix_version(&paths_bad.root_dir.join("brain"), &paths_bad.patch_root),
            None
        );
        let _ = std::fs::remove_dir_all(tmp_bad);

        // Part C: when hotfix fails its 2nd boot and rolls back, ensure_running immediately
        // retries the bundled Brain and succeeds without requiring a manual restart.
        let (tmp_rec, paths_rec) = temp_runtime("hotfix-rollback-retry-ok");
        write_test_hotfix_fixture(&paths_rec, "0.0.26.1", "0.0.26", 1);
        let launched_hotfix_flags = Arc::new(Mutex::new(Vec::<Option<String>>::new()));
        let rec_flags = Arc::clone(&launched_hotfix_flags);
        let exe_rec = std::env::current_exe().expect("test executable");
        let hook_recover: CommandHook = Arc::new(move |rt_paths, addr, fp, token, keys, official| {
            rec_flags.lock().unwrap().push(fp.hotfix_version.clone());
            if fp.hotfix_version.is_some() {
                let mut cmd = Command::new("cmd");
                cmd.args(["/C", "exit 1"]).creation_flags(CREATE_NO_WINDOW);
                return Ok(cmd);
            }
            let base: Vec<(String, String)> = std::env::vars_os()
                .map(|(k, v)| (k.to_string_lossy().into_owned(), v.to_string_lossy().into_owned()))
                .collect();
            let child_env = build_child_env(&base, rt_paths, fp, token, keys, official);
            let mut cmd = Command::new(&exe_rec);
            cmd.args(["--exact", "brain_manager::tests::fake_brain_helper", "--nocapture"])
                .env_clear()
                .envs(child_env)
                .env("TEST_FAKE_BRAIN_HOST", addr.ip().to_string())
                .env("TEST_FAKE_BRAIN_PORT", addr.port().to_string())
                .creation_flags(CREATE_NO_WINDOW);
            Ok(cmd)
        });
        let mgr_rec = BrainManager::for_test(
            false,
            paths_rec.clone(),
            Duration::from_secs(10),
            Duration::from_secs(2),
            Arc::new(probe_listener),
            hook_recover,
        );
        let mut fp_rec = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
        fp_rec.port = allocate_free_port_range(2);
        let _ep_rec = mgr_rec
            .ensure_running(fp_rec)
            .expect("bundled retry after hotfix rollback must succeed");
        assert_eq!(
            *launched_hotfix_flags.lock().unwrap(),
            vec![Some("0.0.26.1".to_string()), None]
        );
        assert!(!paths_rec.patch_root.join("active.json").exists());
        mgr_rec.shutdown();
        let _ = std::fs::remove_dir_all(tmp_rec);
    }

    #[test]
    fn migrate_legacy_profile_handles_fresh_clean_rename_merge_and_idempotency() {
        let base = std::env::temp_dir().join(format!(
            "stardive-profile-mig-{}-{}",
            std::process::id(),
            &generate_owner_token().unwrap()[..8]
        ));
        std::fs::create_dir_all(&base).unwrap();

        // 1. Fresh install -> NotNeeded.
        assert_eq!(migrate_legacy_profile(&base), ProfileMigration::NotNeeded);

        // 2. Clean upgrade -> atomic rename preserving DPAPI blobs & history.
        let legacy_dot = base.join(LEGACY_SERVICE_APP_DIR).join("Service").join(".stardive");
        std::fs::create_dir_all(&legacy_dot).unwrap();
        std::fs::write(legacy_dot.join("memory-raixis.bin"), b"dpapi-memory").unwrap();
        std::fs::write(legacy_dot.join("speaker-eres2netv2-v1.bin"), b"dpapi-voice").unwrap();

        assert_eq!(migrate_legacy_profile(&base), ProfileMigration::Renamed);
        let target_dot = base.join(SERVICE_APP_DIR).join("Service").join(".stardive");
        assert_eq!(
            std::fs::read(target_dot.join("memory-raixis.bin")).unwrap(),
            b"dpapi-memory"
        );
        assert_eq!(
            std::fs::read(target_dot.join("speaker-eres2netv2-v1.bin")).unwrap(),
            b"dpapi-voice"
        );
        assert!(!base.join(LEGACY_SERVICE_APP_DIR).exists());

        // 3. Idempotent re-run -> NotNeeded, even if legacy files remain and user deletes a target file.
        assert_eq!(migrate_legacy_profile(&base), ProfileMigration::NotNeeded);

        // 4. Partial/interrupted prior state (both exist with no sentinel yet) -> copies only missing
        //    files without clobbering target, writes sentinel, and NEVER resurrects later deletions.
        let base_merge = std::env::temp_dir().join(format!(
            "stardive-profile-merge-{}-{}",
            std::process::id(),
            &generate_owner_token().unwrap()[..8]
        ));
        let merge_legacy_dot = base_merge
            .join(LEGACY_SERVICE_APP_DIR)
            .join("Service")
            .join(".stardive");
        let merge_target_dot = base_merge.join(SERVICE_APP_DIR).join("Service").join(".stardive");
        std::fs::create_dir_all(&merge_legacy_dot).unwrap();
        std::fs::create_dir_all(&merge_target_dot).unwrap();
        std::fs::write(merge_target_dot.join("memory-raixis.bin"), b"dpapi-memory").unwrap();
        std::fs::write(merge_legacy_dot.join("memory-raixis.bin"), b"stale-memory").unwrap();
        std::fs::write(merge_legacy_dot.join("raixis_session.bin"), b"old-session").unwrap();

        assert_eq!(
            migrate_legacy_profile(&base_merge),
            ProfileMigration::Merged { copied: 1 }
        );
        assert_eq!(
            std::fs::read(merge_target_dot.join("memory-raixis.bin")).unwrap(),
            b"dpapi-memory"
        );
        assert_eq!(
            std::fs::read(merge_target_dot.join("raixis_session.bin")).unwrap(),
            b"old-session"
        );

        // Simulate user logout deleting raixis_session.bin: next restart must NOT resurrect it.
        std::fs::remove_file(merge_target_dot.join("raixis_session.bin")).unwrap();
        assert_eq!(migrate_legacy_profile(&base_merge), ProfileMigration::NotNeeded);
        assert!(!merge_target_dot.join("raixis_session.bin").exists());

        let _ = std::fs::remove_dir_all(base_merge);
        let _ = std::fs::remove_dir_all(base);
    }

    #[test]
    fn migrate_legacy_webview_profile_renames_once_without_clobbering_target() {
        let base = std::env::temp_dir().join(format!(
            "stardive-webview-mig-{}-{}",
            std::process::id(),
            &generate_owner_token().unwrap()[..8]
        ));
        std::fs::create_dir_all(&base).unwrap();
        assert_eq!(migrate_legacy_webview_profile(&base), ProfileMigration::NotNeeded);

        let legacy_eb = base.join(LEGACY_WEBVIEW_PROFILE_DIR).join("EBWebView");
        std::fs::create_dir_all(&legacy_eb).unwrap();
        std::fs::write(legacy_eb.join("prefs"), b"legacy-prefs").unwrap();

        assert_eq!(migrate_legacy_webview_profile(&base), ProfileMigration::Renamed);
        let target_eb = base.join(WEBVIEW_PROFILE_DIR).join("EBWebView");
        assert_eq!(std::fs::read(target_eb.join("prefs")).unwrap(), b"legacy-prefs");
        assert!(!base.join(LEGACY_WEBVIEW_PROFILE_DIR).exists());

        // Existing target is never overwritten if legacy reappears later.
        std::fs::create_dir_all(&legacy_eb).unwrap();
        std::fs::write(legacy_eb.join("prefs"), b"stale").unwrap();
        assert_eq!(migrate_legacy_webview_profile(&base), ProfileMigration::NotNeeded);
        assert_eq!(std::fs::read(target_eb.join("prefs")).unwrap(), b"legacy-prefs");

        let _ = std::fs::remove_dir_all(base);
    }
}
