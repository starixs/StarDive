//! Dynamic local application catalog matching (OS-neutral, pure),
//! aligned with macOS `ApplicationNames.swift`.
//!
//! All entries come strictly from live OS & software self-reported metadata:
//! - `shell:AppsFolder` localized display names, AUMIDs and verified `.exe` targets
//! - Running process `.exe` version metadata (`FileDescription`, `ProductName`)
//! - Registry `http\UserChoice` system default browser
//!
//! Zero hardcoded third-party brand aliases. Matching rules:
//! 1. Exact case-insensitive match only (no substring or fuzzy guessing).
//! 2. Original / process identity (exe filename/stem, AUMID, PE `ProductName` /
//!    `FileDescription`) strictly outranks localized display name (`shell:AppsFolder`).
//! 3. A tie (>= 2 distinct apps at the deciding tier) resolves to `None` (miss),
//!    never guessing by enumeration order and never falling through to a weaker tier.

use std::collections::HashMap;
use std::sync::{Condvar, Mutex};
use std::time::{Duration, Instant};

fn strip_exe(name: &str) -> &str {
    match name.rsplit_once('.') {
        Some((stem, ext)) if ext.eq_ignore_ascii_case("exe") => stem,
        _ => name,
    }
}

/// Compare just the final component, with an optional case-insensitive .exe suffix.
pub fn exe_matches(image_path: &str, name: &str) -> bool {
    let file = image_path.rsplit(['\\', '/']).next().unwrap_or(image_path);
    let want = strip_exe(name.rsplit(['\\', '/']).next().unwrap_or(name));
    !want.is_empty() && strip_exe(file).eq_ignore_ascii_case(want)
}

struct SingleFlightState<T> {
    cached: Option<(Instant, T)>,
    loading: bool,
}

/// Thread-safe TTL cache with single-flight coalescing so an async background
/// prewarm and an overlapping foreground lookup share a single scan.
pub struct TimedSingleFlightCache<T> {
    ttl: Duration,
    state: Mutex<SingleFlightState<T>>,
    ready: Condvar,
}

impl<T> TimedSingleFlightCache<T> {
    pub fn new(ttl: Duration) -> Self {
        Self {
            ttl,
            state: Mutex::new(SingleFlightState {
                cached: None,
                loading: false,
            }),
            ready: Condvar::new(),
        }
    }

    /// True when the cache currently holds a non-expired value or a load is already in flight.
    pub fn is_fresh_or_loading(&self) -> bool {
        let state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        state.loading || state.cached.as_ref().is_some_and(|(at, _)| at.elapsed() < self.ttl)
    }

    /// Return a cached value if still within TTL; otherwise run `load` once
    /// across concurrent callers and cache the result when `should_cache` is true.
    pub fn get_or_load_if<F, P>(&self, load: F, should_cache: P) -> T
    where
        T: Clone,
        F: FnOnce() -> T,
        P: FnOnce(&T) -> bool,
    {
        {
            let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
            loop {
                if let Some((at, value)) = &state.cached
                    && at.elapsed() < self.ttl
                {
                    return value.clone();
                }
                if state.loading {
                    state = self.ready.wait(state).unwrap_or_else(|e| e.into_inner());
                    continue;
                }
                state.loading = true;
                break;
            }
        }

        struct LoadingGuard<'a, T> {
            cache: &'a TimedSingleFlightCache<T>,
            armed: bool,
        }
        impl<T> Drop for LoadingGuard<'_, T> {
            fn drop(&mut self) {
                if self.armed {
                    let mut state = self.cache.state.lock().unwrap_or_else(|e| e.into_inner());
                    state.loading = false;
                    self.cache.ready.notify_all();
                }
            }
        }

        let mut guard = LoadingGuard {
            cache: self,
            armed: true,
        };
        let fresh = load();
        {
            let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
            if should_cache(&fresh) {
                state.cached = Some((Instant::now(), fresh.clone()));
            }
            state.loading = false;
            guard.armed = false;
            self.ready.notify_all();
        }
        fresh
    }

    pub fn get_or_load<F>(&self, load: F) -> T
    where
        T: Clone,
        F: FnOnce() -> T,
    {
        self.get_or_load_if(load, |_| true)
    }
}

/// Provenance of a discovered catalog entry (`AppsFolder` outranks legacy `App Paths` stubs on ties).
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum CatalogSource {
    #[default]
    AppsFolder,
    AppPaths,
}

/// One verified application entry discovered dynamically from `shell:AppsFolder`
/// or Registry `App Paths`, enriched with multi-locale PE version strings.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CatalogEntry {
    pub display_name: String,
    pub exe_path: Option<String>,
    pub exe_stem: Option<String>,
    pub aumid: Option<String>,
    pub product_names: Vec<String>,
    pub file_descriptions: Vec<String>,
    pub source: CatalogSource,
}

/// Extract the clean package prefix before `_<publisherId>!` from an AUMID
/// (e.g. `Microsoft.WindowsCalculator_8wekyb3d8bbwe!App` -> `Microsoft.WindowsCalculator`).
pub fn short_package_name(aumid: &str) -> Option<&str> {
    let (family, app_id) = aumid.trim().split_once('!')?;
    if app_id.is_empty() {
        return None;
    }
    let (prefix, publisher) = family.rsplit_once('_')?;
    if prefix.is_empty() || publisher.is_empty() || !publisher.bytes().all(|b| b.is_ascii_alphanumeric()) {
        return None;
    }
    Some(prefix)
}

/// Allowed URL schemes for `open` (`CAP-OPEN-01`, mirroring macOS `OpenTarget.linkURL`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OpenLinkScheme {
    Http,
    Https,
    Mailto,
}

/// Validated `http`, `https`, or `mailto` target for `open`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OpenLink {
    pub scheme: OpenLinkScheme,
    pub url: String,
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn unquote_percent_utf8(s: &str) -> Option<String> {
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' {
            let hi = hex_val(*bytes.get(i + 1)?)?;
            let lo = hex_val(*bytes.get(i + 2)?)?;
            out.push((hi << 4) | lo);
            i += 3;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    Some(String::from_utf8_lossy(&out).into_owned())
}

fn ipv4_valid(s: &str) -> bool {
    let parts: Vec<&str> = s.split('.').collect();
    if parts.len() != 4 {
        return false;
    }
    parts.iter().all(|o| {
        !o.is_empty()
            && o.len() <= 3
            && o.bytes().all(|b| b.is_ascii_digit())
            && (*o == "0" || !o.starts_with('0'))
            && o.parse::<u16>().is_ok_and(|v| v <= 255)
    })
}

fn ipv6_valid(s: &str) -> bool {
    if s.is_empty() || s.contains('%') {
        return false;
    }
    let mut parts: Vec<&str> = s.split(':').collect();
    if parts.len() < 3 {
        return false;
    }
    let has_v4_tail = parts.last().is_some_and(|p| p.contains('.'));
    if has_v4_tail {
        let tail = parts.pop().unwrap_or("");
        if !ipv4_valid(tail) {
            return false;
        }
    }
    let max_hextets = if has_v4_tail { 6 } else { 8 };
    if parts.len() > max_hextets + 1 {
        return false;
    }
    let mut skip: Option<usize> = None;
    for (i, p) in parts.iter().enumerate().take(parts.len().saturating_sub(1)).skip(1) {
        if p.is_empty() {
            if skip.is_some() {
                return false;
            }
            skip = Some(i);
        }
    }
    let hextet = |p: &&str| !p.is_empty() && p.len() <= 4 && p.bytes().all(|b| b.is_ascii_hexdigit());
    match skip {
        Some(i) => {
            let mut hi = i;
            let mut lo = parts.len() - i - 1;
            if parts[0].is_empty() {
                hi -= 1;
                if hi > 0 {
                    return false;
                }
            }
            if parts[parts.len() - 1].is_empty() {
                lo -= 1;
                if lo > 0 {
                    return false;
                }
            }
            if hi + lo + 1 > max_hextets {
                return false;
            }
            parts[..hi].iter().all(hextet) && parts[parts.len() - lo..].iter().all(hextet)
        }
        None => parts.len() == max_hextets && !parts[0].is_empty() && parts.iter().all(hextet),
    }
}

fn http_netloc_valid(netloc: &str) -> bool {
    if netloc.is_empty() || netloc.contains('@') || netloc.contains('%') || netloc.ends_with(':') {
        return false;
    }
    let (host, port) = if let Some(rest) = netloc.strip_prefix('[') {
        let Some((bracketed, after)) = rest.split_once(']') else {
            return false;
        };
        let valid_bracketed = if let Some(v_rest) = bracketed.strip_prefix(['v', 'V']) {
            let hex_len = v_rest.bytes().take_while(u8::is_ascii_hexdigit).count();
            hex_len > 0 && v_rest[hex_len..].strip_prefix('.').is_some_and(|t| !t.is_empty())
        } else {
            !ipv4_valid(bracketed) && ipv6_valid(bracketed)
        };
        if !valid_bracketed {
            return false;
        }
        let port = if after.is_empty() {
            ""
        } else if let Some(p) = after.strip_prefix(':') {
            p
        } else {
            return false;
        };
        (bracketed, port)
    } else {
        if netloc.contains(['[', ']']) {
            return false;
        }
        let (h, p) = match netloc.split_once(':') {
            Some((h, p)) => {
                if p.contains(':') {
                    return false;
                }
                (h, p)
            }
            None => (netloc, ""),
        };
        if h.is_empty() || h.starts_with('.') || h.ends_with('.') || h.contains("..") {
            return false;
        }
        if !h.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '.' | '-')) {
            return false;
        }
        (h, p)
    };
    if host.is_empty() {
        return false;
    }
    if port.is_empty() {
        return true;
    }
    if !port.bytes().all(|b| b.is_ascii_digit()) {
        return false;
    }
    let digits = port.trim_start_matches('0');
    if digits.is_empty() || digits.len() > 5 {
        return false;
    }
    digits.parse::<u32>().is_ok_and(|v| (1..=65535).contains(&v))
}

/// Validate a URL target for `open`, mirroring macOS `OpenTarget.linkURL` 1:1.
///
/// - Returns `Ok(None)` when `name` has no URL scheme (including Windows drive paths `C:\...`).
/// - Returns `Err("open_scheme_refused")` for any scheme other than `http`, `https`, `mailto`.
/// - Returns `Err("open_invalid_url")` for malformed URLs (`> 200` chars, backslashes, whitespace,
///   control characters after percent-decoding, userinfo/password, bad host/port, or disallowed
///   `mailto:` query parameters).
pub fn link_url(name: &str) -> Result<Option<OpenLink>, &'static str> {
    let text = name.trim();
    let bytes = text.as_bytes();
    if bytes.is_empty() || !bytes[0].is_ascii_alphabetic() {
        return Ok(None);
    }
    let colon = 1 + bytes[1..]
        .iter()
        .take_while(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'.' | b'-'))
        .count();
    if bytes.get(colon) != Some(&b':') {
        return Ok(None);
    }
    // Single-letter Windows drive paths (`C:\...` / `C:/...`) are local paths, not URL schemes.
    if colon == 1 && bytes.get(2).is_some_and(|&b| b == b'\\' || b == b'/') {
        return Ok(None);
    }
    let scheme = match text[..colon].to_ascii_lowercase().as_str() {
        "http" => OpenLinkScheme::Http,
        "https" => OpenLinkScheme::Https,
        "mailto" => OpenLinkScheme::Mailto,
        _ => return Err("open_scheme_refused"),
    };
    if text.chars().count() > 200
        || text
            .chars()
            .any(|c| c.is_control() || c.is_whitespace() || matches!(c, '\\' | '"' | '<' | '>'))
    {
        return Err("open_invalid_url");
    }
    let Some(decoded) = unquote_percent_utf8(text) else {
        return Err("open_invalid_url");
    };
    if decoded.chars().any(char::is_control) {
        return Err("open_invalid_url");
    }
    let rest = &text[colon + 1..];
    match scheme {
        OpenLinkScheme::Mailto => {
            if rest.starts_with("//") || rest.contains('#') {
                return Err("open_invalid_url");
            }
            let (addr, query) = match rest.split_once('?') {
                Some((a, q)) => (a, Some(q)),
                None => (rest, None),
            };
            let Some((local, domain)) = addr.split_once('@') else {
                return Err("open_invalid_url");
            };
            if local.is_empty()
                || domain.is_empty()
                || local.contains(['@', '/', ':', ',', ';', '?', '&', '%'])
                || !domain
                    .chars()
                    .all(|c| c.is_alphanumeric() || matches!(c, '_' | '.' | '-'))
            {
                return Err("open_invalid_url");
            }
            if let Some(q) = query
                && !q.is_empty()
            {
                for pair in q.split('&') {
                    let Some((k, _v)) = pair.split_once('=') else {
                        return Err("open_invalid_url");
                    };
                    if !matches!(k.to_ascii_lowercase().as_str(), "subject" | "body") {
                        return Err("open_invalid_url");
                    }
                }
            }
        }
        OpenLinkScheme::Http | OpenLinkScheme::Https => {
            let Some(after) = rest.strip_prefix("//") else {
                return Err("open_invalid_url");
            };
            let netloc_end = after.find(['/', '?', '#']).unwrap_or(after.len());
            let netloc = &after[..netloc_end];
            if !http_netloc_valid(netloc) {
                return Err("open_invalid_url");
            }
        }
    }
    Ok(Some(OpenLink {
        scheme,
        url: text.to_string(),
    }))
}

fn well_known_folder_subdirs(name_lower: &str) -> Option<&'static [&'static str]> {
    match name_lower {
        "home" | "home folder" | "主目录" | "用户目录" => Some(&[""]),
        "desktop" | "桌面" => Some(&["Desktop"]),
        "documents" | "文档" => Some(&["Documents"]),
        "downloads" | "下载" => Some(&["Downloads"]),
        "pictures" | "图片" => Some(&["Pictures"]),
        "music" | "音乐" => Some(&["Music"]),
        "movies" | "videos" | "视频" => Some(&["Videos", "Movies"]),
        "public" | "公共" => Some(&["Public"]),
        _ => None,
    }
}

fn normalize_windows_dir(raw: &str) -> Option<String> {
    if raw.is_empty() || raw.contains(['\0', '"', '<', '>', '|', '?', '*']) || raw.chars().any(char::is_control) {
        return None;
    }
    let normalized = raw.replace('/', "\\");
    if normalized.starts_with("\\\\") {
        return None;
    }
    if normalized.split('\\').any(|part| part == "..") {
        return None;
    }
    let bytes = normalized.as_bytes();
    if !(bytes.len() >= 3 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' && bytes[2] == b'\\') {
        return None;
    }
    if normalized[2..].contains(':') {
        return None;
    }
    // Collapse redundant backslashes while preserving `C:\` root, and reject
    // components with trailing spaces or trailing dots (e.g. `.. `, `foo.`, `bar `).
    let mut parts = Vec::new();
    for part in normalized[3..].split('\\') {
        if part.is_empty() || part == "." {
            continue;
        }
        if part.ends_with(' ') || part.ends_with('.') {
            return None;
        }
        parts.push(part);
    }
    let drive = &normalized[..3];
    if parts.is_empty() {
        Some(drive.to_string())
    } else {
        Some(format!("{drive}{}", parts.join("\\")))
    }
}

/// Format a verified Windows folder path as an explicit raw command-line argument
/// for `explorer.exe`: non-root paths are double-quoted so paths containing commas
/// (e.g. `C:\Fixtures\Demo\Photos,2026`) are never split by Explorer's parser; drive
/// roots (`C:\`) stay unquoted so a trailing backslash never escapes a closing quote.
pub fn format_explorer_folder_arg(folder: &str) -> Option<String> {
    let trimmed = folder.trim();
    if trimmed.is_empty() || trimmed.contains('"') || trimmed.chars().any(char::is_control) {
        return None;
    }
    let b = trimmed.as_bytes();
    if b.len() == 3 && b[0].is_ascii_alphabetic() && b[1] == b':' && b[2] == b'\\' {
        return Some(trimmed.to_string());
    }
    let no_trail = trimmed.trim_end_matches('\\');
    if no_trail.is_empty() || no_trail.ends_with(':') {
        return None;
    }
    Some(format!("\"{no_trail}\""))
}

/// Resolve a well-known user folder or verified existing plain directory path (`CAP-OPEN-01`).
///
/// Rejects `..` traversal, UNC paths, invalid characters, and any target for which `is_plain_dir`
/// returns false (files, app binaries, or reparse points/symlinks).
pub fn resolve_folder(name: &str, user_profile: &str, is_plain_dir: &dyn Fn(&str) -> bool) -> Option<String> {
    let trimmed = name.trim();
    if trimmed.is_empty() || name.contains('\0') || name.chars().any(char::is_control) {
        return None;
    }
    if trimmed.split(['\\', '/']).any(|part| part == "..") {
        return None;
    }
    let profile = user_profile.trim().trim_end_matches(['\\', '/']);
    let low = trimmed.to_lowercase();
    if let Some(subdirs) = well_known_folder_subdirs(&low) {
        if profile.is_empty() {
            return None;
        }
        for sub in subdirs {
            let candidate = if sub.is_empty() {
                profile.to_string()
            } else {
                format!("{profile}\\{sub}")
            };
            if let Some(clean) = normalize_windows_dir(&candidate)
                && is_plain_dir(&clean)
            {
                return Some(clean);
            }
        }
        return None;
    }
    if trimmed == "~" {
        if profile.is_empty() {
            return None;
        }
        let clean = normalize_windows_dir(profile)?;
        return is_plain_dir(&clean).then_some(clean);
    }
    if let Some(rest) = name.strip_prefix("~/").or_else(|| name.strip_prefix("~\\")) {
        if profile.is_empty() {
            return None;
        }
        let candidate = format!("{profile}\\{}", rest.trim_start_matches(['\\', '/']));
        let clean = normalize_windows_dir(&candidate)?;
        return is_plain_dir(&clean).then_some(clean);
    }
    let clean = normalize_windows_dir(name)?;
    is_plain_dir(&clean).then_some(clean)
}

/// Secret/PII-free classification of an `open` query for diagnostic logs (`CAP-OPEN-01`, `CAP-PRIM-04`).
pub fn classify_open_query_kind(name: &str) -> &'static str {
    let trimmed = name.trim();
    match link_url(trimmed) {
        Ok(Some(_)) | Err(_) => return "url",
        Ok(None) => {}
    }
    let low = trimmed.to_lowercase();
    if well_known_folder_subdirs(&low).is_some()
        || trimmed == "~"
        || trimmed.starts_with("~/")
        || trimmed.starts_with("~\\")
        || trimmed.starts_with('/')
        || (trimmed.len() >= 3
            && trimmed.as_bytes()[0].is_ascii_alphabetic()
            && trimmed.as_bytes()[1] == b':'
            && matches!(trimmed.as_bytes()[2], b'\\' | b'/'))
    {
        return "folder";
    }
    if is_default_browser_query(trimmed) {
        return "default_browser";
    }
    "app"
}

/// Format a secret/PII-free structured diagnostic line for `open` lookup failures (`CAP-PRIM-04`).
/// Never contains raw query text, URLs, or file paths.
pub fn format_open_diag(
    code: &str,
    query_kind: &str,
    stage: &str,
    catalog_count: usize,
    has_default_browser: bool,
) -> String {
    format!(
        "INFO stardive open_diag code={code} query_kind={query_kind} stage={stage} catalog_count={catalog_count} has_default_browser={has_default_browser}"
    )
}

fn push_unique_ci(dst: &mut Vec<String>, values: Vec<String>) {
    for val in values {
        let trimmed = val.trim();
        if trimmed.is_empty() {
            continue;
        }
        let norm = normalize_exact(trimmed);
        if !dst.iter().any(|existing| normalize_exact(existing) == norm) {
            dst.push(trimmed.to_string());
        }
    }
}

/// Merge secondary catalog entries (e.g. Registry `App Paths`) into primary entries
/// (`shell:AppsFolder`), deduplicating by BOTH `aumid` and canonical `exe_path` keys
/// while keeping `AppsFolder` display names and provenance intact and combining
/// multi-locale PE metadata.
pub fn merge_catalog_entries(mut primary: Vec<CatalogEntry>, secondary: Vec<CatalogEntry>) -> Vec<CatalogEntry> {
    let aumid_key = |e: &CatalogEntry| -> Option<String> {
        e.aumid
            .as_deref()
            .map(str::trim)
            .filter(|id| !id.is_empty())
            .map(|id| format!("aumid:{}", id.to_ascii_lowercase()))
    };
    let exe_key = |e: &CatalogEntry| -> Option<String> {
        e.exe_path
            .as_deref()
            .map(str::trim)
            .filter(|p| !p.is_empty())
            .map(|p| canonical_app_key(p, None))
    };

    let mut by_aumid: HashMap<String, usize> = HashMap::new();
    let mut by_exe: HashMap<String, usize> = HashMap::new();
    for (idx, entry) in primary.iter().enumerate() {
        if let Some(ak) = aumid_key(entry) {
            by_aumid.entry(ak).or_insert(idx);
        }
        if let Some(ek) = exe_key(entry) {
            by_exe.entry(ek).or_insert(idx);
        }
    }

    for item in secondary {
        let ak = aumid_key(&item);
        let ek = exe_key(&item);
        if ak.is_none() && ek.is_none() {
            continue;
        }
        let existing = ak
            .as_deref()
            .and_then(|k| by_aumid.get(k).copied())
            .or_else(|| ek.as_deref().and_then(|k| by_exe.get(k).copied()));
        if let Some(pos) = existing {
            push_unique_ci(&mut primary[pos].product_names, item.product_names);
            push_unique_ci(&mut primary[pos].file_descriptions, item.file_descriptions);
            if let Some(k) = ak {
                by_aumid.entry(k).or_insert(pos);
            }
            if let Some(k) = ek {
                by_exe.entry(k).or_insert(pos);
            }
        } else {
            let pos = primary.len();
            if let Some(k) = ak {
                by_aumid.entry(k).or_insert(pos);
            }
            if let Some(k) = ek {
                by_exe.entry(k).or_insert(pos);
            }
            primary.push(item);
        }
    }
    primary
}

/// System default HTTP browser read from Windows Registry `http\UserChoice`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DefaultBrowser {
    pub prog_id: String,
    pub exe_path: String,
    pub exe_stem: String,
}

/// Process `.exe` version strings read from `GetFileVersionInfoW`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct VersionNames {
    pub file_description: Option<String>,
    pub product_name: Option<String>,
}

/// How a query matched an application, matching macOS `ApplicationNames.Match`.
/// `Identity` strictly beats `Localized`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MatchTier {
    /// Executable filename/stem, package AUMID, PE `ProductName`, or the single
    /// system default browser from `http\UserChoice`.
    Identity,
    /// Localized display name from `shell:AppsFolder` or PE `FileDescription`.
    Localized,
}

/// Normalize an exact label for case-insensitive comparison (trim only, no fuzzy edits).
pub fn normalize_exact(raw: &str) -> String {
    raw.trim().to_lowercase()
}

/// Normalize an executable name or stem (trim, lowercase, optional `.exe` suffix stripped).
pub fn normalize_exe_name(raw: &str) -> String {
    let s = raw.trim().to_lowercase();
    s.strip_suffix(".exe").unwrap_or(&s).to_string()
}

/// Extract the lowercase executable stem from a Windows path, if any.
pub fn exe_stem(path: &str) -> Option<String> {
    let file = path.rsplit(['\\', '/']).next()?.trim();
    let stem = strip_exe(file);
    (!stem.is_empty()).then(|| stem.to_ascii_lowercase())
}

/// Validate a local `.exe` path (drive-letter anchored, no traversal or args).
pub fn is_local_exe(path: &str) -> bool {
    let p = path.as_bytes();
    p.len() > 6
        && p[0].is_ascii_alphabetic()
        && p[1..3] == *b":\\"
        && !path[3..].contains([':', '"', '/', '%'])
        && path.to_ascii_lowercase().ends_with(".exe")
        && !path.split('\\').any(|part| part == "..")
}

/// Parse the executable path from a Windows shell `open\command` string such as
/// `"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --single-argument %1`.
pub fn parse_command_exe(command: &str) -> Option<String> {
    let s = command.trim();
    if s.is_empty() {
        return None;
    }
    let path = if let Some(rest) = s.strip_prefix('"') {
        rest.split('"').next()?.trim()
    } else {
        let lower = s.to_ascii_lowercase();
        // Ignore ".exe" inside a directory component. A malformed suffix
        // in the filename must not let an argument become part of the path.
        let end = lower
            .match_indices(".exe")
            .map(|(idx, suffix)| idx + suffix.len())
            .find(|&end| {
                !s[end..]
                    .bytes()
                    .take_while(|b| !b.is_ascii_whitespace())
                    .any(|b| b == b'\\')
            })?;
        if let Some(next) = s.as_bytes().get(end)
            && !next.is_ascii_whitespace()
        {
            return None;
        }
        s[..end].trim()
    };
    is_local_exe(path).then(|| path.to_string())
}

const DENIED_HANDLER_STEMS: &[&str] = &[
    "cmd",
    "powershell",
    "pwsh",
    "wscript",
    "cscript",
    "mshta",
    "rundll32",
    "openwith",
    "conhost",
    "regsvr32",
    "msiexec",
];

/// True when `path` refers to a generic script/shell/loader host that must NEVER
/// be launched as a URL or `mailto:` handler.
pub fn is_denied_handler_exe(path: &str) -> bool {
    exe_stem(path).is_some_and(|stem| {
        DENIED_HANDLER_STEMS
            .iter()
            .any(|denied| stem.eq_ignore_ascii_case(denied))
    })
}

/// Parse a Windows shell `open\command` executable path and reject generic
/// script/shell/loader hosts (`cmd`, `powershell`, `rundll32`, `mshta`, etc.).
pub fn parse_safe_handler_exe(command: &str) -> Option<String> {
    let exe = parse_command_exe(command)?;
    (!is_denied_handler_exe(&exe)).then_some(exe)
}

/// Verified `mailto:` handler executable and strictly allow-listed compose prefix arguments.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MailtoCommand {
    pub exe_path: String,
    pub prefix_args: Vec<String>,
}

fn tokenize_command_args(rest: &str) -> Option<Vec<String>> {
    if rest.chars().any(char::is_control) {
        return None;
    }
    let mut tokens = Vec::new();
    let mut chars = rest.chars().peekable();
    while let Some(&c) = chars.peek() {
        if c.is_whitespace() {
            chars.next();
            continue;
        }
        if c == '"' {
            chars.next();
            let mut tok = String::new();
            let mut closed = false;
            for ch in chars.by_ref() {
                if ch == '"' {
                    closed = true;
                    break;
                }
                tok.push(ch);
            }
            if !closed {
                return None;
            }
            tokens.push(tok);
        } else {
            let mut tok = String::new();
            while let Some(&ch) = chars.peek() {
                if ch.is_whitespace() {
                    break;
                }
                if ch == '"' {
                    return None;
                }
                tok.push(ch);
                chars.next();
            }
            tokens.push(tok);
        }
    }
    Some(tokens)
}

/// Parse a Windows `mailto\shell\open\command` template into a safe local executable and
/// strictly allow-listed compose prefix arguments (`CAP-OPEN-01`):
/// - Rejects generic script/shell/loader hosts (`is_denied_handler_exe`).
/// - Accepts ONLY bare `"<exe>" "%1"` / `"<exe>" %1`, Outlook compose switches
///   (`-c IPM.Note /mailto %1`, `-c IPM.Note /m %1`, `/c IPM.Note /m %1`, `/c IPM.Note /mailto %1`,
///   `/m %1`, `/mailto %1`), or Thunderbird compose switches (`-osint -compose %1`, `-compose %1`).
/// - Rejects missing `%1`, `DelegateExecute`-only templates, or any unknown switch.
pub fn parse_mailto_command(command: &str) -> Option<MailtoCommand> {
    let s = command.trim();
    if s.is_empty() {
        return None;
    }
    let (exe, rest) = if let Some(after_open) = s.strip_prefix('"') {
        let (path, tail) = after_open.split_once('"')?;
        (path.trim(), tail.trim())
    } else {
        let lower = s.to_ascii_lowercase();
        let idx = lower.find(".exe")?;
        let end = idx + 4;
        if let Some(next) = s.as_bytes().get(end)
            && !next.is_ascii_whitespace()
        {
            return None;
        }
        (s[..end].trim(), s[end..].trim())
    };
    if !is_local_exe(exe) || is_denied_handler_exe(exe) {
        return None;
    }
    let args = tokenize_command_args(rest)?;
    let lower: Vec<String> = args.iter().map(|a| a.to_ascii_lowercase()).collect();
    let refs: Vec<&str> = lower.iter().map(String::as_str).collect();
    let prefix_args: Vec<String> = match refs.as_slice() {
        ["%1"] => Vec::new(),
        ["-c", "ipm.note", "/mailto", "%1"] => vec!["-c".into(), "IPM.Note".into(), "/mailto".into()],
        ["-c", "ipm.note", "/m", "%1"] => vec!["-c".into(), "IPM.Note".into(), "/m".into()],
        ["/c", "ipm.note", "/mailto", "%1"] => vec!["/c".into(), "IPM.Note".into(), "/mailto".into()],
        ["/c", "ipm.note", "/m", "%1"] => vec!["/c".into(), "IPM.Note".into(), "/m".into()],
        ["/m", "%1"] => vec!["/m".into()],
        ["/mailto", "%1"] => vec!["/mailto".into()],
        ["-osint", "-compose", "%1"] => vec!["-osint".into(), "-compose".into()],
        ["-compose", "%1"] => vec!["-compose".into()],
        _ => return None,
    };
    Some(MailtoCommand {
        exe_path: exe.to_string(),
        prefix_args,
    })
}

fn normalize_exe_path(path: &str) -> String {
    let norm = path.trim().replace('/', "\\").to_ascii_lowercase();
    let bytes = norm.as_bytes();
    if bytes.len() >= 3 && bytes[0].is_ascii_alphabetic() && bytes[1] == b':' && bytes[2] == b'\\' {
        let mut parts = Vec::new();
        for part in norm[3..].split('\\') {
            if !part.is_empty() && part != "." {
                parts.push(part);
            }
        }
        return format!("{}{}", &norm[..3], parts.join("\\"));
    }
    let mut parts = Vec::new();
    for part in norm.split('\\') {
        if !part.is_empty() && part != "." {
            parts.push(part);
        }
    }
    parts.join("\\")
}

/// System-level default-browser query (resolved exclusively via Registry `http\UserChoice`).
pub fn is_default_browser_query(query: &str) -> bool {
    matches!(
        normalize_exact(query).as_str(),
        "浏览器" | "browser" | "默认浏览器" | "系统默认浏览器" | "default browser"
    )
}

/// Whether `registered` (`shell:AppsFolder` target) and `running` (`QueryFullProcessImageNameW`)
/// refer to the same executable (exact path or launcher -> `app/<same>.exe` pair).
pub fn same_app_image(registered: &str, running: &str) -> bool {
    let reg_norm = normalize_exe_path(registered);
    let run_norm = normalize_exe_path(running);
    if reg_norm == run_norm {
        return true;
    }
    let Some((reg_dir, reg_file)) = reg_norm.rsplit_once('\\') else {
        return false;
    };
    let expected_worker = format!("{reg_dir}\\app\\{reg_file}");
    expected_worker == run_norm
}

/// Canonical app key for deduplicating multiple processes/windows of the same installed app.
pub fn canonical_app_key(image_path: &str, package_app_id: Option<&str>) -> String {
    if let Some(aumid) = package_app_id
        && !aumid.trim().is_empty()
    {
        return format!("aumid:{}", aumid.trim().to_ascii_lowercase());
    }
    let norm = normalize_exe_path(image_path);
    // Collapse `<dir>\app\<name>.exe` onto `<dir>\<name>.exe` so launcher & worker count as one app.
    if let Some((parent, file)) = norm.rsplit_once('\\')
        && let Some(grandparent) = parent.strip_suffix("\\app")
    {
        return format!("exe:{grandparent}\\{file}");
    }
    format!("exe:{norm}")
}

fn exact_eq(candidate: &str, query_norm: &str) -> bool {
    !query_norm.is_empty() && normalize_exact(candidate) == query_norm
}

/// Classify how a running process matches `query` (exact case-insensitive only):
/// - `Some(MatchTier::Identity)` for executable filename/stem, AUMID, PE `ProductName`,
///   or the system default browser (`http\UserChoice`).
/// - `Some(MatchTier::Localized)` for PE `FileDescription` or an exact `shell:AppsFolder`
///   localized display name.
/// - `None` when not matched.
pub fn classify_process(
    query: &str,
    image_path: &str,
    package_app_id: Option<&str>,
    version: &VersionNames,
    default_browser: Option<&DefaultBrowser>,
    catalog: &[CatalogEntry],
) -> Option<MatchTier> {
    let q = normalize_exact(query);
    if q.is_empty() {
        return None;
    }
    // 1. Identity tier: process executable name/stem, package AUMID, PE ProductName,
    //    or system-level http\UserChoice default browser.
    if exe_matches(image_path, query) {
        return Some(MatchTier::Identity);
    }
    if package_app_id
        .is_some_and(|id| exact_eq(id, &q) || short_package_name(id).is_some_and(|short| exact_eq(short, &q)))
    {
        return Some(MatchTier::Identity);
    }
    if version.product_name.as_deref().is_some_and(|p| exact_eq(p, &q)) {
        return Some(MatchTier::Identity);
    }
    if is_default_browser_query(query)
        && let Some(browser) = default_browser
        && (same_app_image(&browser.exe_path, image_path) || exe_matches(image_path, &browser.exe_stem))
    {
        return Some(MatchTier::Identity);
    }
    // 2. Localized tier: PE FileDescription or exact match on dynamic `shell:AppsFolder` display name.
    if version.file_description.as_deref().is_some_and(|d| exact_eq(d, &q)) {
        return Some(MatchTier::Localized);
    }
    for entry in catalog {
        if !exact_eq(&entry.display_name, &q) {
            continue;
        }
        if let Some(aumid) = &entry.aumid
            && package_app_id.is_some_and(|pid_aumid| pid_aumid.eq_ignore_ascii_case(aumid))
        {
            return Some(MatchTier::Localized);
        }
        if let Some(path) = &entry.exe_path
            && same_app_image(path, image_path)
        {
            return Some(MatchTier::Localized);
        }
        if let Some(stem) = &entry.exe_stem
            && exe_matches(image_path, stem)
        {
            return Some(MatchTier::Localized);
        }
    }
    None
}

/// Multi-locale running-process classifier aligned 1:1 with `lookup_catalog`:
/// - `Identity`: executable filename/stem, AUMID or `short_package_name`, multi-locale
///   PE `ProductName`, or system default browser (`http\UserChoice`).
/// - `Localized`: exact `shell:AppsFolder` display name or multi-locale PE `FileDescription`.
pub fn classify_process_multi(
    query: &str,
    image_path: &str,
    package_app_id: Option<&str>,
    product_names: &[String],
    file_descriptions: &[String],
    default_browser: Option<&DefaultBrowser>,
    catalog: &[CatalogEntry],
) -> Option<MatchTier> {
    let q = normalize_exact(query);
    if q.is_empty() {
        return None;
    }
    if exe_matches(image_path, query) {
        return Some(MatchTier::Identity);
    }
    if package_app_id
        .is_some_and(|id| exact_eq(id, &q) || short_package_name(id).is_some_and(|short| exact_eq(short, &q)))
    {
        return Some(MatchTier::Identity);
    }
    if product_names.iter().any(|p| exact_eq(p, &q)) {
        return Some(MatchTier::Identity);
    }
    if is_default_browser_query(query)
        && let Some(browser) = default_browser
        && (same_app_image(&browser.exe_path, image_path) || exe_matches(image_path, &browser.exe_stem))
    {
        return Some(MatchTier::Identity);
    }
    if file_descriptions.iter().any(|d| exact_eq(d, &q)) {
        return Some(MatchTier::Localized);
    }
    for entry in catalog {
        if !exact_eq(&entry.display_name, &q) {
            continue;
        }
        if let Some(aumid) = &entry.aumid
            && package_app_id.is_some_and(|pid_aumid| pid_aumid.eq_ignore_ascii_case(aumid))
        {
            return Some(MatchTier::Localized);
        }
        if let Some(path) = &entry.exe_path
            && same_app_image(path, image_path)
        {
            return Some(MatchTier::Localized);
        }
        if let Some(stem) = &entry.exe_stem
            && exe_matches(image_path, stem)
        {
            return Some(MatchTier::Localized);
        }
    }
    None
}

/// Outcome of deciding a unique winning app across running processes.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum UniqueApp {
    Found(String),
    Ambiguous,
    NotFound,
}

/// Decide the single winning `app_key` across all matched running processes,
/// distinguishing `Ambiguous` ties from `NotFound`:
/// - `Identity` strictly beats `Localized`.
/// - `>= 2` distinct `app_key`s at the deciding tier return `UniqueApp::Ambiguous`.
pub fn decide_unique_app_lookup<I>(matches: I) -> UniqueApp
where
    I: IntoIterator<Item = (String, MatchTier)>,
{
    let mut identity: Vec<String> = Vec::new();
    let mut localized: Vec<String> = Vec::new();
    for (key, tier) in matches {
        let bucket = match tier {
            MatchTier::Identity => &mut identity,
            MatchTier::Localized => &mut localized,
        };
        if !bucket.contains(&key) {
            bucket.push(key);
        }
    }
    let winners = if !identity.is_empty() { &identity } else { &localized };
    match winners.len() {
        0 => UniqueApp::NotFound,
        1 => UniqueApp::Found(winners[0].clone()),
        _ => UniqueApp::Ambiguous,
    }
}

/// Running process descriptor for strict Mac-aligned target selection.
#[derive(Debug, Clone)]
pub struct RunningCandidate<'a> {
    pub app_key: String,
    pub tier: MatchTier,
    pub payload: &'a str,
}

/// Decide the single winning `app_key` across all matched running processes:
/// - `Identity` strictly beats `Localized` (a localized match never beats an identity match).
/// - If >= 2 distinct `app_key`s match at the deciding tier, returns `None` (tie = miss).
pub fn decide_unique_app<I>(matches: I) -> Option<String>
where
    I: IntoIterator<Item = (String, MatchTier)>,
{
    match decide_unique_app_lookup(matches) {
        UniqueApp::Found(key) => Some(key),
        UniqueApp::Ambiguous | UniqueApp::NotFound => None,
    }
}

/// Unique dynamic catalog resolution result.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ResolvedTarget {
    Desktop(String),
    Packaged(String),
}

fn entry_target(entry: &CatalogEntry) -> Option<ResolvedTarget> {
    if let Some(aumid) = &entry.aumid {
        Some(ResolvedTarget::Packaged(aumid.clone()))
    } else {
        entry.exe_path.clone().map(ResolvedTarget::Desktop)
    }
}

fn target_key(target: &ResolvedTarget) -> String {
    match target {
        ResolvedTarget::Packaged(aumid) => format!("aumid:{}", aumid.to_ascii_lowercase()),
        ResolvedTarget::Desktop(path) => canonical_app_key(path, None),
    }
}

/// Outcome of a strict dynamic catalog lookup (`lookup_catalog`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CatalogLookup {
    Found(ResolvedTarget),
    Ambiguous,
    NotFound,
}

fn unique_lookup(targets: Vec<ResolvedTarget>) -> CatalogLookup {
    let mut unique: Vec<(String, ResolvedTarget)> = Vec::new();
    for t in targets {
        let k = target_key(&t);
        if !unique.iter().any(|(prev, _)| prev == &k) {
            unique.push((k, t));
        }
    }
    match unique.len() {
        0 => CatalogLookup::NotFound,
        1 => CatalogLookup::Found(unique.remove(0).1),
        _ => CatalogLookup::Ambiguous,
    }
}

fn resolve_tier_hits(hits: Vec<(ResolvedTarget, CatalogSource)>) -> CatalogLookup {
    let all_targets: Vec<ResolvedTarget> = hits.iter().map(|(t, _)| t.clone()).collect();
    let res = unique_lookup(all_targets);
    if res == CatalogLookup::Ambiguous {
        let has_apps_folder = hits.iter().any(|(_, src)| *src == CatalogSource::AppsFolder);
        let has_app_paths = hits.iter().any(|(_, src)| *src == CatalogSource::AppPaths);
        if has_apps_folder && has_app_paths {
            let apps_folder_only: Vec<ResolvedTarget> = hits
                .into_iter()
                .filter_map(|(t, src)| (src == CatalogSource::AppsFolder).then_some(t))
                .collect();
            if let CatalogLookup::Found(winner) = unique_lookup(apps_folder_only) {
                return CatalogLookup::Found(winner);
            }
        }
    }
    res
}

/// Resolve a query against the dynamic catalog (`shell:AppsFolder` + `App Paths`) and
/// system default browser (`http\UserChoice`), distinguishing `Ambiguous` from `NotFound`
/// while strictly following Mac `ApplicationNames.swift` (`CAP-OPEN-01`):
/// - Exact case-insensitive match only, zero hardcoded third-party aliases.
/// - `Identity` (default browser / AUMID / `short_package_name` / `.exe` filename or stem /
///   multi-locale PE `ProductName`) strictly beats `Localized` (`shell:AppsFolder` display name /
///   multi-locale PE `FileDescription`).
/// - When a tier ties across `AppsFolder` and legacy `AppPaths` stubs (e.g. Windows 11 MSIX
///   `Paint` vs `pbrush.exe`), a unique `AppsFolder` winner takes precedence; ties within
///   `AppsFolder` or within `AppPaths` fail closed as `CatalogLookup::Ambiguous`.
pub fn lookup_catalog(
    query: &str,
    catalog: &[CatalogEntry],
    default_browser: Option<&DefaultBrowser>,
) -> CatalogLookup {
    let trimmed = query.trim();
    let q = normalize_exact(trimmed);
    if q.is_empty()
        || trimmed.starts_with('-')
        || trimmed.contains(['\\', '/', '\0'])
        || trimmed.chars().any(char::is_control)
    {
        return CatalogLookup::NotFound;
    }
    // 1. System default browser query -> strictly Registry http\UserChoice.
    if is_default_browser_query(trimmed) {
        let Some(browser) = default_browser else {
            return CatalogLookup::NotFound;
        };
        let matches: Vec<(ResolvedTarget, CatalogSource)> = catalog
            .iter()
            .filter(|e| {
                e.exe_path
                    .as_deref()
                    .is_some_and(|p| same_app_image(p, &browser.exe_path))
                    || e.exe_stem
                        .as_deref()
                        .is_some_and(|s| s.eq_ignore_ascii_case(&browser.exe_stem))
            })
            .filter_map(|e| entry_target(e).map(|t| (t, e.source)))
            .collect();
        if !matches.is_empty() {
            return resolve_tier_hits(matches);
        }
        return if is_local_exe(&browser.exe_path) && !is_denied_handler_exe(&browser.exe_path) {
            CatalogLookup::Found(ResolvedTarget::Desktop(browser.exe_path.clone()))
        } else {
            CatalogLookup::NotFound
        };
    }

    // 2. Partition all exact matches into Identity vs Localized tiers.
    let q_stem = normalize_exe_name(trimmed);
    let mut identity_hits: Vec<(ResolvedTarget, CatalogSource)> = Vec::new();
    let mut localized_hits: Vec<(ResolvedTarget, CatalogSource)> = Vec::new();
    for entry in catalog {
        let Some(target) = entry_target(entry) else {
            continue;
        };
        let is_identity = entry
            .aumid
            .as_deref()
            .is_some_and(|id| exact_eq(id, &q) || short_package_name(id).is_some_and(|short| exact_eq(short, &q)))
            || entry
                .exe_stem
                .as_deref()
                .is_some_and(|s| !q_stem.is_empty() && s.eq_ignore_ascii_case(&q_stem))
            || entry.exe_path.as_deref().is_some_and(|p| {
                p.rsplit(['\\', '/'])
                    .next()
                    .is_some_and(|file| file.eq_ignore_ascii_case(trimmed))
            })
            || entry.product_names.iter().any(|p| exact_eq(p, &q));
        if is_identity {
            identity_hits.push((target, entry.source));
        } else if exact_eq(&entry.display_name, &q) || entry.file_descriptions.iter().any(|d| exact_eq(d, &q)) {
            localized_hits.push((target, entry.source));
        }
    }

    if !identity_hits.is_empty() {
        // Identity tier decides; never fall through to Localized on a tie.
        return resolve_tier_hits(identity_hits);
    }
    resolve_tier_hits(localized_hits)
}

/// Resolve a query against the dynamic `shell:AppsFolder` catalog and system
/// default browser (`http\UserChoice`), strictly following Mac `ApplicationNames.swift`:
/// - Exact case-insensitive match only, zero hardcoded third-party aliases.
/// - `Identity` (default browser / AUMID / `.exe` filename or stem) strictly beats
///   `Localized` (`shell:AppsFolder` display name).
/// - A tie (>= 2 distinct apps at the deciding tier) returns `None` (never guesses).
pub fn resolve_catalog(
    query: &str,
    catalog: &[CatalogEntry],
    default_browser: Option<&DefaultBrowser>,
) -> Option<ResolvedTarget> {
    match lookup_catalog(query, catalog, default_browser) {
        CatalogLookup::Found(target) => Some(target),
        CatalogLookup::Ambiguous | CatalogLookup::NotFound => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_catalog() -> Vec<CatalogEntry> {
        vec![
            CatalogEntry {
                display_name: "样例聊天".into(),
                exe_path: Some(r"C:\Apps\SampleChat\SampleChat.exe".into()),
                exe_stem: Some("samplechat".into()),
                aumid: None,
                product_names: vec!["Sample Chat".into(), "样例聊天".into()],
                file_descriptions: vec!["Sample Chat Messenger".into()],
                source: CatalogSource::AppsFolder,
            },
            CatalogEntry {
                display_name: "样例网盘".into(),
                exe_path: Some(r"C:\Program Files\SampleDrive\SampleDrive.exe".into()),
                exe_stem: Some("sampledrive".into()),
                aumid: None,
                product_names: vec!["Sample Drive".into()],
                file_descriptions: vec![],
                source: CatalogSource::AppsFolder,
            },
            CatalogEntry {
                display_name: "Sample Browser".into(),
                exe_path: Some(r"C:\Program Files\SampleBrowser\sbrowser.exe".into()),
                exe_stem: Some("sbrowser".into()),
                aumid: None,
                product_names: vec!["Sample Browser".into()],
                file_descriptions: vec![],
                source: CatalogSource::AppsFolder,
            },
            CatalogEntry {
                display_name: "Alt Browser".into(),
                exe_path: Some(r"C:\Program Files\AltBrowser\altbrowser.exe".into()),
                exe_stem: Some("altbrowser".into()),
                aumid: None,
                product_names: vec!["Alt Browser".into()],
                file_descriptions: vec![],
                source: CatalogSource::AppsFolder,
            },
            CatalogEntry {
                display_name: "样例记事".into(),
                exe_path: None,
                exe_stem: None,
                aumid: Some("Example.SampleNotes_8wekyb3d8bbwe!App".into()),
                product_names: vec![],
                file_descriptions: vec![],
                source: CatalogSource::AppsFolder,
            },
        ]
    }

    #[test]
    fn multi_id_lookup_matches_display_exe_aumid_short_package_and_product_names() {
        let mut entries = sample_catalog();
        let browser = sample_browser();
        for query in [
            "样例聊天",
            "SampleChat",
            "SampleChat.exe",
            "Sample Chat",
            "Sample Chat Messenger",
            "browser",
            "Example.SampleNotes_8wekyb3d8bbwe!App",
            "Example.SampleNotes",
            "样例记事",
        ] {
            assert!(
                matches!(lookup_catalog(query, &entries, Some(&browser)), CatalogLookup::Found(_)),
                "expected match for {query:?}"
            );
        }
        for invalid in [
            "样例聊天 --flag",
            "--flag",
            r"C:\Apps\SampleChat\SampleChat.exe",
            "https://example.org",
        ] {
            assert_eq!(
                lookup_catalog(invalid, &entries, Some(&browser)),
                CatalogLookup::NotFound,
                "expected NotFound for {invalid:?}"
            );
        }
        entries[1].display_name = "共享名称".into();
        entries[0].display_name = "共享名称".into();
        assert_eq!(lookup_catalog("共享名称", &entries, None), CatalogLookup::Ambiguous);
    }

    #[test]
    fn short_package_name_extracts_clean_prefix_before_publisher_id() {
        assert_eq!(
            short_package_name("Microsoft.WindowsCalculator_8wekyb3d8bbwe!App"),
            Some("Microsoft.WindowsCalculator")
        );
        assert_eq!(
            short_package_name("Example.Sample_App_8wekyb3d8bbwe!App"),
            Some("Example.Sample_App")
        );
        assert_eq!(short_package_name("PlainNoBang"), None);
        assert_eq!(short_package_name("NoPublisher!App"), None);
        assert_eq!(short_package_name("_8wekyb3d8bbwe!App"), None);
        assert_eq!(short_package_name("Bad_pub-id!App"), None);
        assert_eq!(short_package_name("Example.App_8wekyb3d8bbwe!"), None);
    }

    #[test]
    fn shared_open_resolution_contract_fixture_matches_windows_catalog_and_url_folder_rules() {
        let mut dir = std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let fixture_path = loop {
            let candidate = dir.join("protocol/client-contract/open_resolution.json");
            if candidate.is_file() {
                break candidate;
            }
            assert!(dir.pop(), "protocol/client-contract/open_resolution.json not found");
        };
        let raw = std::fs::read_to_string(&fixture_path).expect("read open_resolution.json");
        let doc: serde_json::Value = serde_json::from_str(&raw).expect("parse open_resolution.json");
        assert_eq!(doc["schema"], 1);

        // 1. URL validation cases
        for case in doc["url_cases"].as_array().expect("url_cases array") {
            let cid = case["id"].as_str().unwrap();
            let input = case["input"].as_str().unwrap();
            let expect = case["expect"].as_str().unwrap();
            match expect {
                "url" | "draft" => {
                    let link = link_url(input)
                        .unwrap_or_else(|e| panic!("{cid}: unexpected error {e}"))
                        .unwrap_or_else(|| panic!("{cid}: expected Some(OpenLink) for {input:?}"));
                    let got_scheme = match link.scheme {
                        OpenLinkScheme::Http => "http",
                        OpenLinkScheme::Https => "https",
                        OpenLinkScheme::Mailto => "mailto",
                    };
                    assert_eq!(got_scheme, case["expect_scheme"].as_str().unwrap(), "{cid}");
                }
                "not_url" => {
                    assert_eq!(link_url(input), Ok(None), "{cid}");
                }
                "error" => {
                    let expected_err = case["expect_error"].as_str().unwrap();
                    assert_eq!(link_url(input), Err(expected_err), "{cid}");
                }
                other => panic!("{cid}: unknown url expect {other}"),
            }
        }

        // 2. Folder resolution cases
        let profile = r"C:\SyntheticProfile\tester";
        let valid_dirs = [
            profile.to_string(),
            format!(r"{profile}\Desktop"),
            format!(r"{profile}\Downloads"),
            format!(r"{profile}\Documents"),
            format!(r"{profile}\Pictures"),
            format!(r"{profile}\Music"),
            format!(r"{profile}\Videos"),
            format!(r"{profile}\Public"),
        ];
        let is_plain_dir = |p: &str| valid_dirs.iter().any(|d| d.eq_ignore_ascii_case(p));
        for case in doc["folder_cases"].as_array().expect("folder_cases array") {
            let cid = case["id"].as_str().unwrap();
            let input = case["input"].as_str().unwrap();
            let resolved = resolve_folder(input, profile, &is_plain_dir);
            if let Some(sub) = case["expect_subpath"].as_str() {
                let expected = if sub.is_empty() {
                    profile.to_string()
                } else {
                    format!(r"{profile}\{sub}")
                };
                assert_eq!(resolved, Some(expected), "{cid}");
            } else {
                assert_eq!(resolved, None, "{cid}");
            }
        }
        // Windows localized folder names and safe plain paths also resolve, while drive paths are not URL schemes.
        assert_eq!(
            resolve_folder("桌面", profile, &is_plain_dir),
            Some(format!(r"{profile}\Desktop"))
        );
        assert_eq!(
            resolve_folder("下载", profile, &is_plain_dir),
            Some(format!(r"{profile}\Downloads"))
        );
        assert_eq!(
            resolve_folder("视频", profile, &is_plain_dir),
            Some(format!(r"{profile}\Videos"))
        );
        assert_eq!(
            resolve_folder("~/Downloads", profile, &is_plain_dir),
            Some(format!(r"{profile}\Downloads"))
        );
        assert_eq!(resolve_folder("~/../secret", profile, &is_plain_dir), None);
        assert_eq!(link_url(r"C:\SyntheticProfile\tester\Desktop"), Ok(None));

        // 2b. System default-browser queries (CAP-OPEN-01 symmetric with macOS OpenTarget)
        let synthetic_browser = DefaultBrowser {
            prog_id: "SampleBrowserURL".into(),
            exe_path: r"C:\Apps\SampleBrowser\browser.exe".into(),
            exe_stem: "browser".into(),
        };
        for case in doc["default_browser_queries"]
            .as_array()
            .expect("default_browser_queries array")
        {
            let cid = case["id"].as_str().unwrap();
            let query = case["query"].as_str().unwrap();
            let expect = case["expect_is_default_browser"].as_bool().unwrap();
            assert_eq!(is_default_browser_query(query), expect, "{cid}");
            if expect {
                assert_eq!(
                    lookup_catalog(query, &[], Some(&synthetic_browser)),
                    CatalogLookup::Found(ResolvedTarget::Desktop(synthetic_browser.exe_path.clone())),
                    "{cid}: expected default browser target"
                );
                assert_eq!(
                    lookup_catalog(query, &[], None),
                    CatalogLookup::NotFound,
                    "{cid}: missing default browser must fail closed"
                );
            }
        }

        // 3. Multi-ID app matching cases
        for case in doc["app_cases"].as_array().expect("app_cases array") {
            let cid = case["id"].as_str().unwrap();
            let query = case
                .get("windows_query")
                .and_then(|v| v.as_str())
                .unwrap_or_else(|| case["query"].as_str().unwrap());
            let mut entries = Vec::new();
            let mut id_by_target: Vec<(ResolvedTarget, String)> = Vec::new();
            for item in case["catalog"].as_array().expect("catalog array") {
                let entry_id = item["id"].as_str().unwrap().to_string();
                let entry = CatalogEntry {
                    display_name: item["display_name"].as_str().unwrap().to_string(),
                    exe_path: item["exe_path"].as_str().map(str::to_string),
                    exe_stem: item["exe_stem"].as_str().map(str::to_string),
                    aumid: item["aumid"].as_str().map(str::to_string),
                    product_names: item["product_names"]
                        .as_array()
                        .unwrap()
                        .iter()
                        .filter_map(|v| v.as_str().map(str::to_string))
                        .collect(),
                    file_descriptions: item["file_descriptions"]
                        .as_array()
                        .unwrap()
                        .iter()
                        .filter_map(|v| v.as_str().map(str::to_string))
                        .collect(),
                    source: CatalogSource::AppsFolder,
                };
                if let Some(t) = entry_target(&entry) {
                    id_by_target.push((t, entry_id));
                }
                entries.push(entry);
            }
            let got = lookup_catalog(query, &entries, None);
            match case["expect_outcome"].as_str().unwrap() {
                "found" => {
                    let expected_winner = case["expect_winner_id"].as_str().unwrap();
                    let CatalogLookup::Found(target) = got else {
                        panic!("{cid}: expected Found({expected_winner}), got {got:?}");
                    };
                    let got_id = id_by_target
                        .iter()
                        .find(|(t, _)| *t == target)
                        .map(|(_, id)| id.as_str());
                    assert_eq!(got_id, Some(expected_winner), "{cid}");
                }
                "ambiguous" => assert_eq!(got, CatalogLookup::Ambiguous, "{cid}"),
                "not_found" => assert_eq!(got, CatalogLookup::NotFound, "{cid}"),
                other => panic!("{cid}: unknown expect_outcome {other}"),
            }
        }
    }

    #[test]
    fn merge_catalog_preserves_apps_folder_display_name_and_deduplicates_by_key() {
        let primary = vec![
            CatalogEntry {
                display_name: "样例聊天".into(),
                exe_path: Some(r"C:\Apps\SampleChat\SampleChat.exe".into()),
                exe_stem: Some("samplechat".into()),
                aumid: None,
                product_names: vec!["Sample Chat".into()],
                file_descriptions: vec![],
                source: CatalogSource::AppsFolder,
            },
            // Primary entry with BOTH aumid AND exe_path (e.g. Store-packaged Win32 app).
            CatalogEntry {
                display_name: "样例画图".into(),
                exe_path: Some(r"C:\Program Files\WindowsApps\SamplePaint\mspaint.exe".into()),
                exe_stem: Some("mspaint".into()),
                aumid: Some("Example.SamplePaint_8wekyb3d8bbwe!App".into()),
                product_names: vec!["Paint".into()],
                file_descriptions: vec![],
                source: CatalogSource::AppsFolder,
            },
        ];
        let secondary = vec![
            CatalogEntry {
                display_name: "Sample Chat Secondary".into(),
                exe_path: Some(r"c:\apps\\samplechat\.\samplechat.exe".into()),
                exe_stem: Some("samplechat".into()),
                aumid: None,
                product_names: vec!["sample chat".into(), "样例聊天".into()],
                file_descriptions: vec!["Chat App".into()],
                source: CatalogSource::AppPaths,
            },
            // Matching exe_path against primary entry that ALSO carries aumid -> MUST merge, never duplicate!
            CatalogEntry {
                display_name: "MSPaint AppPath".into(),
                exe_path: Some(r"C:\Program Files\WindowsApps\SamplePaint\mspaint.exe".into()),
                exe_stem: Some("mspaint".into()),
                aumid: None,
                product_names: vec!["画图".into()],
                file_descriptions: vec!["Paint App".into()],
                source: CatalogSource::AppPaths,
            },
            CatalogEntry {
                display_name: "Extra Tool".into(),
                exe_path: Some(r"C:\Apps\Extra\extra.exe".into()),
                exe_stem: Some("extra".into()),
                aumid: None,
                product_names: vec!["Extra Tool".into()],
                file_descriptions: vec![],
                source: CatalogSource::AppPaths,
            },
        ];
        let merged = merge_catalog_entries(primary, secondary);
        assert_eq!(merged.len(), 3);
        assert_eq!(merged[0].display_name, "样例聊天");
        assert_eq!(merged[0].product_names, vec!["Sample Chat", "样例聊天"]);
        assert_eq!(merged[0].file_descriptions, vec!["Chat App"]);
        assert_eq!(merged[1].display_name, "样例画图");
        assert_eq!(merged[1].product_names, vec!["Paint", "画图"]);
        assert_eq!(merged[1].file_descriptions, vec!["Paint App"]);
        assert_eq!(merged[2].display_name, "Extra Tool");
        // Redundant slashes and `.` collapse in canonical_app_key and same_app_image.
        assert_eq!(
            canonical_app_key(r"C:\Apps\\SampleChat\.\SampleChat.exe", None),
            canonical_app_key(r"C:\Apps\SampleChat\SampleChat.exe", None)
        );
        assert!(same_app_image(
            r"C:\Apps\\SampleChat\.\SampleChat.exe",
            r"C:\Apps\SampleChat\app\SampleChat.exe"
        ));
    }

    #[test]
    fn apps_folder_beats_legacy_app_paths_stub_while_intra_source_ties_stay_ambiguous() {
        // Windows 11 MSIX Paint in AppsFolder vs legacy System32 pbrush/mspaint stub in AppPaths.
        let win11_paint = [
            CatalogEntry {
                display_name: "画图".into(),
                exe_path: None,
                exe_stem: None,
                aumid: Some("Microsoft.Paint_8wekyb3d8bbwe!App".into()),
                product_names: vec!["Paint".into(), "画图".into()],
                file_descriptions: vec![],
                source: CatalogSource::AppsFolder,
            },
            CatalogEntry {
                display_name: "画图".into(),
                exe_path: Some(r"C:\Windows\System32\mspaint.exe".into()),
                exe_stem: Some("mspaint".into()),
                aumid: None,
                product_names: vec!["Paint".into(), "画图".into()],
                file_descriptions: vec!["画图".into()],
                source: CatalogSource::AppPaths,
            },
        ];
        assert_eq!(
            lookup_catalog("Paint", &win11_paint, None),
            CatalogLookup::Found(ResolvedTarget::Packaged("Microsoft.Paint_8wekyb3d8bbwe!App".into()))
        );
        assert_eq!(
            lookup_catalog("画图", &win11_paint, None),
            CatalogLookup::Found(ResolvedTarget::Packaged("Microsoft.Paint_8wekyb3d8bbwe!App".into()))
        );

        // Two distinct AppsFolder apps tying -> MUST fail closed as Ambiguous!
        let intra_apps_folder = [
            CatalogEntry {
                display_name: "画图".into(),
                exe_path: Some(r"C:\A\paint.exe".into()),
                exe_stem: Some("paint".into()),
                source: CatalogSource::AppsFolder,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "画图".into(),
                exe_path: Some(r"C:\B\paint.exe".into()),
                exe_stem: Some("paint".into()),
                source: CatalogSource::AppsFolder,
                ..CatalogEntry::default()
            },
        ];
        assert_eq!(
            lookup_catalog("画图", &intra_apps_folder, None),
            CatalogLookup::Ambiguous
        );

        // Two distinct AppPaths-only entries tying -> MUST fail closed as Ambiguous!
        let intra_app_paths = [
            CatalogEntry {
                display_name: "Tool".into(),
                exe_path: Some(r"C:\A\tool.exe".into()),
                exe_stem: Some("tool".into()),
                source: CatalogSource::AppPaths,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "Tool".into(),
                exe_path: Some(r"C:\B\tool.exe".into()),
                exe_stem: Some("tool".into()),
                source: CatalogSource::AppPaths,
                ..CatalogEntry::default()
            },
        ];
        assert_eq!(lookup_catalog("tool", &intra_app_paths, None), CatalogLookup::Ambiguous);
    }

    #[test]
    fn explorer_folder_arg_quotes_commas_keeps_root_unquoted_and_rejects_trailing_space_or_dot() {
        assert_eq!(format_explorer_folder_arg(r"C:\"), Some(r"C:\".into()));
        assert_eq!(
            format_explorer_folder_arg(r"C:\SyntheticProfile\alice\Photos,2026"),
            Some(r#""C:\SyntheticProfile\alice\Photos,2026""#.into())
        );
        assert_eq!(
            format_explorer_folder_arg(r"C:\SyntheticProfile\alice\Desktop\"),
            Some(r#""C:\SyntheticProfile\alice\Desktop""#.into())
        );
        assert_eq!(format_explorer_folder_arg("C:\\bad\"dir"), None);

        let always_dir = |_: &str| true;
        assert_eq!(resolve_folder(r"C:\Temp\foo.", r"C:\Temp", &always_dir), None);
        assert_eq!(resolve_folder(r"C:\Temp\bar ", r"C:\Temp", &always_dir), None);
        assert_eq!(resolve_folder(r"C:\Temp\bar \sub", r"C:\Temp", &always_dir), None);
        assert_eq!(resolve_folder(r"C:\Temp\.. \sub", r"C:\Temp", &always_dir), None);
        assert_eq!(resolve_folder("~/bar ", r"C:\Temp", &always_dir), None);
        assert_eq!(
            resolve_folder("  desktop  ", r"C:\Temp", &always_dir),
            Some(r"C:\Temp\Desktop".into())
        );
        assert_eq!(
            resolve_folder(r"C:\Temp\Photos,2026", r"C:\Temp", &always_dir),
            Some(r"C:\Temp\Photos,2026".into())
        );
    }

    #[test]
    fn handler_denylist_and_mailto_command_parser_hardening() {
        for host in [
            r"C:\Windows\System32\cmd.exe",
            r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            r"C:\Program Files\PowerShell\7\pwsh.exe",
            r"C:\Windows\System32\wscript.exe",
            r"C:\Windows\System32\cscript.exe",
            r"C:\Windows\System32\mshta.exe",
            r"C:\Windows\System32\rundll32.exe",
            r"C:\Windows\System32\OpenWith.exe",
            r"C:\Windows\System32\conhost.exe",
            r"C:\Windows\System32\regsvr32.exe",
            r"C:\Windows\System32\msiexec.exe",
        ] {
            assert!(is_denied_handler_exe(host), "must deny {host}");
            assert_eq!(parse_safe_handler_exe(&format!("\"{host}\" \"%1\"")), None);
            assert_eq!(parse_mailto_command(&format!("\"{host}\" \"%1\"")), None);
        }

        assert_eq!(
            parse_mailto_command(r#""C:\Program Files\MailApp\mail.exe" "%1""#),
            Some(MailtoCommand {
                exe_path: r"C:\Program Files\MailApp\mail.exe".into(),
                prefix_args: vec![],
            })
        );
        assert_eq!(
            parse_mailto_command(r"C:\Program Files\MailApp\mail.exe %1"),
            Some(MailtoCommand {
                exe_path: r"C:\Program Files\MailApp\mail.exe".into(),
                prefix_args: vec![],
            })
        );
        assert_eq!(
            parse_mailto_command(r#""C:\Program Files\Microsoft Office\OUTLOOK.EXE" -c IPM.Note /mailto "%1""#),
            Some(MailtoCommand {
                exe_path: r"C:\Program Files\Microsoft Office\OUTLOOK.EXE".into(),
                prefix_args: vec!["-c".into(), "IPM.Note".into(), "/mailto".into()],
            })
        );
        assert_eq!(
            parse_mailto_command(r#""C:\Program Files\Microsoft Office\OUTLOOK.EXE" /m "%1""#),
            Some(MailtoCommand {
                exe_path: r"C:\Program Files\Microsoft Office\OUTLOOK.EXE".into(),
                prefix_args: vec!["/m".into()],
            })
        );
        assert_eq!(
            parse_mailto_command(r#""C:\Program Files\Mozilla Thunderbird\thunderbird.exe" -osint -compose "%1""#),
            Some(MailtoCommand {
                exe_path: r"C:\Program Files\Mozilla Thunderbird\thunderbird.exe".into(),
                prefix_args: vec!["-osint".into(), "-compose".into()],
            })
        );
        assert_eq!(
            parse_mailto_command(r#""C:\Program Files\Mozilla Thunderbird\thunderbird.exe" -compose "%1""#),
            Some(MailtoCommand {
                exe_path: r"C:\Program Files\Mozilla Thunderbird\thunderbird.exe".into(),
                prefix_args: vec!["-compose".into()],
            })
        );

        // Reject unsupported flags, missing `%1`, extra trailing args, and rundll32 shims.
        for bad in [
            r#""C:\Program Files\MailApp\mail.exe""#,
            r#""C:\Program Files\MailApp\mail.exe" --eval "%1""#,
            r#""C:\Program Files\Mozilla Thunderbird\thunderbird.exe" -ProfileManager "%1""#,
            r#""C:\Program Files\MailApp\mail.exe" "%1" --extra"#,
            r#""C:\Windows\System32\rundll32.exe" url.dll,MailToProtocolHandler %1"#,
            "",
        ] {
            assert_eq!(parse_mailto_command(bad), None, "must reject {bad}");
        }
    }

    #[test]
    fn classify_open_query_kind_and_diag_never_leak_raw_queries() {
        assert_eq!(classify_open_query_kind("https://secret.example/token=abc"), "url");
        assert_eq!(classify_open_query_kind("file:///etc/passwd"), "url");
        assert_eq!(classify_open_query_kind("desktop"), "folder");
        assert_eq!(classify_open_query_kind(r"C:\Private\Secret"), "folder");
        assert_eq!(classify_open_query_kind("默认浏览器"), "default_browser");
        assert_eq!(classify_open_query_kind("MyPrivateApp"), "app");
        let line = format_open_diag("open_not_found", "app", "running", 42, true);
        assert!(line.contains("code=open_not_found"));
        assert!(line.contains("query_kind=app"));
        assert!(line.contains("stage=running"));
        assert!(line.contains("catalog_count=42"));
        assert!(line.contains("has_default_browser=true"));
    }

    fn sample_browser() -> DefaultBrowser {
        DefaultBrowser {
            prog_id: "SampleBrowserHTM".into(),
            exe_path: r"C:\Program Files\SampleBrowser\sbrowser.exe".into(),
            exe_stem: "sbrowser".into(),
        }
    }

    #[test]
    fn mixed_case_exe_suffix_matches_without_relaxing_the_stem() {
        let image = r"C:\Apps\示例.App.ExE";
        assert_eq!(exe_stem(image).as_deref(), Some("示例.app"));
        for query in ["示例.app", "示例.APP.eXe", r"D:\Tools\示例.app.EXE"] {
            assert!(exe_matches(image, query));
            assert_eq!(
                classify_process(query, image, None, &VersionNames::default(), None, &[]),
                Some(MatchTier::Identity)
            );
        }
        assert!(!exe_matches(image, "示例"));
        assert!(!exe_matches(image, "示例.app.exe.bak"));
        assert!(!exe_matches(image, ".eXe"));
    }

    #[test]
    fn command_exe_only_stops_at_an_executable_boundary() {
        for exe in [
            r"C:\Tools.exe\Browser\browser.exe",
            r"C:\Tools.ExE-preview\Browser Beta\browser.exe",
            r"D:\工具\browser.exe.preview\Browser.EXE",
        ] {
            assert_eq!(parse_command_exe(&format!("{exe} --open %1")).as_deref(), Some(exe));
            assert_eq!(parse_command_exe(exe).as_deref(), Some(exe));
        }
        assert_eq!(parse_command_exe(r"C:\Browser\browser.exe.bak %1"), None);
        assert_eq!(parse_command_exe(r"C:\Browser\browser.exe.bak --open other.exe"), None);
        assert_eq!(
            parse_command_exe(r"C:\Browser\browser.exe --open other.exe").as_deref(),
            Some(r"C:\Browser\browser.exe")
        );
    }

    #[test]
    fn parses_quoted_and_unquoted_registry_browser_commands() {
        assert_eq!(
            parse_command_exe(r#""C:\Program Files\SampleBrowser\sbrowser.exe" --single-argument %1"#),
            Some(r"C:\Program Files\SampleBrowser\sbrowser.exe".into())
        );
        assert_eq!(
            parse_command_exe(r"C:\Program Files\AltBrowser\altbrowser.exe %1"),
            Some(r"C:\Program Files\AltBrowser\altbrowser.exe".into())
        );
        assert_eq!(parse_command_exe(r"\\server\share\evil.exe %1"), None);
        assert_eq!(parse_command_exe(r"cmd.exe /c calc"), None);
    }

    #[test]
    fn no_hardcoded_third_party_brand_aliases() {
        let cat = sample_catalog();
        let browser = sample_browser();
        // Unrelated spoken nicknames are NOT hardcoded; only exact system/app names match.
        assert_eq!(resolve_catalog("谷歌浏览器", &cat, Some(&browser)), None);
        assert_eq!(resolve_catalog("微软浏览器", &cat, Some(&browser)), None);
        // Official self-reported names, process stems, and system default browser DO match.
        assert_eq!(
            resolve_catalog("Alt Browser", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\AltBrowser\altbrowser.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("altbrowser", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\AltBrowser\altbrowser.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("Sample Browser", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\SampleBrowser\sbrowser.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("默认浏览器", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\SampleBrowser\sbrowser.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("浏览器", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\SampleBrowser\sbrowser.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("browser", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\SampleBrowser\sbrowser.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("样例网盘", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\SampleDrive\SampleDrive.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("样例记事", &cat, Some(&browser)),
            Some(ResolvedTarget::Packaged("Example.SampleNotes_8wekyb3d8bbwe!App".into()))
        );
    }

    #[test]
    fn identity_outranks_localized_and_ties_return_none() {
        let cat = vec![
            CatalogEntry {
                display_name: "Notes".into(),
                exe_path: Some(r"C:\Localized\localized_notes.exe".into()),
                exe_stem: Some("localized_notes".into()),
                aumid: None,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "笔记应用".into(),
                exe_path: Some(r"C:\Original\Notes.exe".into()),
                exe_stem: Some("notes".into()),
                aumid: None,
                ..CatalogEntry::default()
            },
        ];
        // Process identity (`Notes.exe`) strictly beats localized display name (`Notes`).
        assert_eq!(
            resolve_catalog("Notes", &cat, None),
            Some(ResolvedTarget::Desktop(r"C:\Original\Notes.exe".into()))
        );
        // Two distinct apps sharing the same localized display name -> miss (None), never guess.
        let dup_localized = vec![
            CatalogEntry {
                display_name: "工具".into(),
                exe_path: Some(r"C:\A\a.exe".into()),
                exe_stem: Some("a".into()),
                aumid: None,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "工具".into(),
                exe_path: Some(r"C:\B\b.exe".into()),
                exe_stem: Some("b".into()),
                aumid: None,
                ..CatalogEntry::default()
            },
        ];
        assert_eq!(resolve_catalog("工具", &dup_localized, None), None);
        // Two distinct apps tying at Identity tier must NOT fall through to Localized tier!
        let tie_identity = vec![
            CatalogEntry {
                display_name: "A".into(),
                exe_path: Some(r"C:\A\tool.exe".into()),
                exe_stem: Some("tool".into()),
                aumid: None,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "B".into(),
                exe_path: Some(r"C:\B\tool.exe".into()),
                exe_stem: Some("tool".into()),
                aumid: None,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "tool".into(),
                exe_path: Some(r"C:\C\other.exe".into()),
                exe_stem: Some("other".into()),
                aumid: None,
                ..CatalogEntry::default()
            },
        ];
        assert_eq!(resolve_catalog("tool", &tie_identity, None), None);
        // Launcher + worker of the same app count as one app, not a tie.
        assert_eq!(
            decide_unique_app([
                (
                    canonical_app_key(r"C:\Apps\SampleChat\SampleChat.exe", None),
                    MatchTier::Localized
                ),
                (
                    canonical_app_key(r"C:\Apps\SampleChat\app\SampleChat.exe", None),
                    MatchTier::Localized
                ),
            ]),
            Some("exe:c:\\apps\\samplechat\\samplechat.exe".into())
        );
    }

    #[test]
    fn classifies_running_processes_strictly_without_substring_guessing() {
        let cat = sample_catalog();
        let browser = sample_browser();
        assert_eq!(
            classify_process(
                "SampleChat",
                r"C:\Apps\SampleChat\app\SampleChat.exe",
                None,
                &VersionNames::default(),
                Some(&browser),
                &cat,
            ),
            Some(MatchTier::Identity)
        );
        assert_eq!(
            classify_process(
                "样例聊天",
                r"C:\Apps\SampleChat\app\SampleChat.exe",
                None,
                &VersionNames::default(),
                Some(&browser),
                &cat,
            ),
            Some(MatchTier::Localized)
        );
        // Substring must never match.
        assert_eq!(
            classify_process(
                "Sample",
                r"C:\Apps\SampleChat\app\SampleChat.exe",
                None,
                &VersionNames::default(),
                Some(&browser),
                &cat,
            ),
            None
        );
        // PE FileDescription matches at Localized tier (aligned with classify_process_multi & lookup_catalog).
        assert_eq!(
            classify_process(
                "Windows 资源管理器",
                r"C:\Windows\explorer.exe",
                None,
                &VersionNames {
                    file_description: Some("Windows 资源管理器".into()),
                    product_name: None,
                },
                None,
                &[],
            ),
            Some(MatchTier::Localized)
        );
        // PE ProductName matches at Identity tier.
        assert_eq!(
            classify_process(
                "Microsoft Edge",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
                None,
                &VersionNames {
                    file_description: Some("Microsoft Edge".into()),
                    product_name: Some("Microsoft Edge".into()),
                },
                None,
                &[],
            ),
            Some(MatchTier::Identity)
        );
        // Well-known folder aliases trim leading/trailing whitespace symmetrically with macOS,
        // while raw filesystem paths preserve strict trailing-space rejection (`C:\Temp\bar `, `~/bar `).
        let dirs = [
            r"C:\Fixtures\Demo",
            r"C:\Fixtures\Demo\Desktop",
            r"C:\Fixtures\Demo\Videos",
        ];
        let is_dir = |p: &str| dirs.iter().any(|d| d.eq_ignore_ascii_case(p));
        assert_eq!(
            resolve_folder("  桌面  ", r"C:\Fixtures\Demo", &is_dir).as_deref(),
            Some(r"C:\Fixtures\Demo\Desktop")
        );
        assert_eq!(
            resolve_folder(r"C:\Fixtures\Demo\Desktop", r"C:\Fixtures\Demo", &is_dir).as_deref(),
            Some(r"C:\Fixtures\Demo\Desktop")
        );
        assert_eq!(
            resolve_folder(r"C:\Fixtures\Demo\Desktop ", r"C:\Fixtures\Demo", &is_dir),
            None
        );
        assert_eq!(
            resolve_folder(" videos ", r"C:\Fixtures\Demo", &is_dir).as_deref(),
            Some(r"C:\Fixtures\Demo\Videos")
        );
        assert_eq!(
            resolve_folder(" 视频 ", r"C:\Fixtures\Demo", &is_dir).as_deref(),
            Some(r"C:\Fixtures\Demo\Videos")
        );
    }

    #[test]
    fn single_flight_cache_coalesces_concurrent_loads_and_respects_ttl() {
        use std::sync::Arc;
        use std::sync::atomic::{AtomicUsize, Ordering};

        let cache = Arc::new(TimedSingleFlightCache::<Vec<u32>>::new(Duration::from_millis(80)));
        let calls = Arc::new(AtomicUsize::new(0));
        assert!(!cache.is_fresh_or_loading());

        let entered = Arc::new((Mutex::new(false), Condvar::new()));
        let release = Arc::new((Mutex::new(false), Condvar::new()));

        let c1 = Arc::clone(&cache);
        let calls1 = Arc::clone(&calls);
        let entered1 = Arc::clone(&entered);
        let release1 = Arc::clone(&release);
        let bg = std::thread::spawn(move || {
            c1.get_or_load_if(
                || {
                    calls1.fetch_add(1, Ordering::SeqCst);
                    {
                        let mut flag = entered1.0.lock().unwrap();
                        *flag = true;
                        entered1.1.notify_all();
                    }
                    let mut go = release1.0.lock().unwrap();
                    while !*go {
                        go = release1.1.wait(go).unwrap();
                    }
                    vec![1, 2, 3]
                },
                |v| !v.is_empty(),
            )
        });

        // Wait until background prewarm is in flight.
        {
            let mut flag = entered.0.lock().unwrap();
            while !*flag {
                flag = entered.1.wait(flag).unwrap();
            }
        }
        assert!(cache.is_fresh_or_loading());

        // Start a foreground lookup while prewarm is still running.
        let c2 = Arc::clone(&cache);
        let calls2 = Arc::clone(&calls);
        let fg = std::thread::spawn(move || {
            c2.get_or_load_if(
                || {
                    calls2.fetch_add(1, Ordering::SeqCst);
                    vec![9]
                },
                |v| !v.is_empty(),
            )
        });

        std::thread::sleep(Duration::from_millis(15));
        {
            let mut go = release.0.lock().unwrap();
            *go = true;
            release.1.notify_all();
        }

        assert_eq!(bg.join().unwrap(), vec![1, 2, 3]);
        assert_eq!(fg.join().unwrap(), vec![1, 2, 3]);
        assert_eq!(calls.load(Ordering::SeqCst), 1, "overlapping calls must coalesce");
        assert!(cache.is_fresh_or_loading());

        // Wait for TTL expiry and verify refresh runs cleanly.
        std::thread::sleep(Duration::from_millis(95));
        assert!(!cache.is_fresh_or_loading());
        let refreshed = cache.get_or_load_if(
            || {
                calls.fetch_add(1, Ordering::SeqCst);
                vec![4, 5]
            },
            |v| !v.is_empty(),
        );
        assert_eq!(refreshed, vec![4, 5]);
        assert_eq!(calls.load(Ordering::SeqCst), 2);
    }

    #[test]
    fn single_flight_cache_does_not_poison_on_empty_or_panic() {
        use std::sync::Arc;

        let cache = Arc::new(TimedSingleFlightCache::<Vec<u32>>::new(Duration::from_secs(30)));

        // Empty result rejected by predicate must not poison the cache.
        let empty = cache.get_or_load_if(Vec::new, |v| !v.is_empty());
        assert!(empty.is_empty());
        assert!(!cache.is_fresh_or_loading());

        // A panicking loader must clear loading state and never deadlock later callers.
        let c = Arc::clone(&cache);
        let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _ = c.get_or_load_if(|| -> Vec<u32> { panic!("boom") }, |v| !v.is_empty());
        }));
        assert!(panicked.is_err());
        assert!(!cache.is_fresh_or_loading());

        let recovered = cache.get_or_load_if(|| vec![42], |v| !v.is_empty());
        assert_eq!(recovered, vec![42]);
        assert!(cache.is_fresh_or_loading());
    }
}
