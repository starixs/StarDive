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

#[cfg(feature = "client-core")]
use crate::winlist::exe_matches;

#[cfg(not(feature = "client-core"))]
fn exe_matches(image_path: &str, name: &str) -> bool {
    let file = image_path.rsplit(['\\', '/']).next().unwrap_or(image_path);
    let stem = file
        .strip_suffix(".exe")
        .or_else(|| file.strip_suffix(".EXE"))
        .unwrap_or(file);
    let want = name.rsplit(['\\', '/']).next().unwrap_or(name);
    let want = want
        .strip_suffix(".exe")
        .or_else(|| want.strip_suffix(".EXE"))
        .unwrap_or(want);
    !want.is_empty() && stem.eq_ignore_ascii_case(want)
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
/// or Registry `App Paths`, enriched with multi-locale PE version strings, MSIX
/// package manifest / PRI localized display names, and verified execution aliases.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct CatalogEntry {
    pub display_name: String,
    pub localized_display_names: Vec<String>,
    pub exe_path: Option<String>,
    pub exe_stem: Option<String>,
    pub alias_stems: Vec<String>,
    pub aumid: Option<String>,
    pub product_names: Vec<String>,
    pub file_descriptions: Vec<String>,
    pub source: CatalogSource,
}

/// Metadata extracted read-only from an MSIX package's `AppxManifest.xml` for one `<Application>`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct AppxManifestInfo {
    pub package_name: Option<String>,
    pub properties_display_name: Option<String>,
    pub executable: Option<String>,
    pub visual_display_name: Option<String>,
    pub visual_short_name: Option<String>,
    pub execution_aliases: Vec<String>,
}

fn decode_xml_entities(raw: &str) -> String {
    if !raw.contains('&') {
        return raw.to_string();
    }
    let mut out = String::with_capacity(raw.len());
    let bytes = raw.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'&'
            && let Some(rel_semi) = raw[i + 1..].find(';')
            && rel_semi <= 10
        {
            let entity = &raw[i + 1..i + 1 + rel_semi];
            let decoded_char = match entity {
                "amp" => Some('&'),
                "lt" => Some('<'),
                "gt" => Some('>'),
                "quot" => Some('"'),
                "apos" => Some('\''),
                _ if entity.starts_with("#x") || entity.starts_with("#X") => {
                    u32::from_str_radix(&entity[2..], 16).ok().and_then(char::from_u32)
                }
                _ if entity.starts_with('#') => entity[1..].parse::<u32>().ok().and_then(char::from_u32),
                _ => None,
            };
            if let Some(ch) = decoded_char {
                out.push(ch);
                i += rel_semi + 2;
                continue;
            }
        }
        let ch = raw[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn xml_local_name(tag: &str) -> &str {
    tag.rsplit_once(':').map_or(tag, |(_, local)| local)
}

fn xml_attr(attrs: &str, want: &str) -> Option<String> {
    let bytes = attrs.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        let name_start = i;
        while i < bytes.len()
            && !bytes[i].is_ascii_whitespace()
            && bytes[i] != b'='
            && bytes[i] != b'/'
            && bytes[i] != b'>'
        {
            i += 1;
        }
        if i == name_start {
            i += 1;
            continue;
        }
        let attr_name = &attrs[name_start..i];
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() || bytes[i] != b'=' {
            continue;
        }
        i += 1;
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() || (bytes[i] != b'"' && bytes[i] != b'\'') {
            continue;
        }
        let quote = bytes[i];
        i += 1;
        let val_start = i;
        while i < bytes.len() && bytes[i] != quote {
            i += 1;
        }
        if i >= bytes.len() {
            break;
        }
        let val = &attrs[val_start..i];
        i += 1;
        if xml_local_name(attr_name).eq_ignore_ascii_case(want) {
            let decoded = decode_xml_entities(val).trim().to_string();
            return (!decoded.is_empty()).then_some(decoded);
        }
    }
    None
}

/// Extract read-only identity, display-name resource keys, executable path, and official
/// `<AppExecutionAlias>` stems from a Windows MSIX `AppxManifest.xml` for `app_id`.
///
/// Zero external XML crate dependencies; strictly bounded and panic-free on arbitrary input.
pub fn parse_appx_manifest(xml: &str, app_id: &str) -> AppxManifestInfo {
    const MAX_MANIFEST_BYTES: usize = 1024 * 1024;
    if xml.is_empty() || xml.len() > MAX_MANIFEST_BYTES {
        return AppxManifestInfo::default();
    }
    let want_app_id = app_id.trim();
    let mut info = AppxManifestInfo::default();

    #[derive(Default)]
    struct AppCandidate {
        id: String,
        executable: Option<String>,
        visual_display_name: Option<String>,
        visual_short_name: Option<String>,
        execution_aliases: Vec<String>,
    }

    let mut apps: Vec<AppCandidate> = Vec::new();
    let mut in_properties = false;
    let mut in_prop_display_name = false;
    let mut prop_display_buf = String::new();
    let mut cur_app: Option<AppCandidate> = None;

    let mut prop_display_raw: Option<String> = None;

    let bytes = xml.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] != b'<' {
            let start = i;
            while i < bytes.len() && bytes[i] != b'<' {
                i += 1;
            }
            if in_prop_display_name {
                prop_display_buf.push_str(&decode_xml_entities(&xml[start..i]));
            }
            continue;
        }
        // Handle XML comments (`<!-- ... -->`), CDATA (`<![CDATA[ ... ]]>`), and PIs (`<? ... ?>`).
        if xml[i..].starts_with("<!--") {
            if let Some(end) = xml[i + 4..].find("-->") {
                i += 4 + end + 3;
                continue;
            }
            break;
        }
        if xml[i..].starts_with("<![CDATA[") {
            if let Some(end) = xml[i + 9..].find("]]>") {
                if in_prop_display_name {
                    prop_display_buf.push_str(&xml[i + 9..i + 9 + end]);
                }
                i += 9 + end + 3;
                continue;
            }
            break;
        }
        if xml[i..].starts_with("<?") {
            if let Some(end) = xml[i + 2..].find("?>") {
                i += 2 + end + 2;
                continue;
            }
            break;
        }
        // Find matching `>` respecting quoted attribute values.
        let tag_start = i + 1;
        let mut j = tag_start;
        let mut quote: u8 = 0;
        while j < bytes.len() {
            let b = bytes[j];
            if quote != 0 {
                if b == quote {
                    quote = 0;
                }
            } else if b == b'"' || b == b'\'' {
                quote = b;
            } else if b == b'>' {
                break;
            }
            j += 1;
        }
        if j >= bytes.len() {
            break;
        }
        let raw_tag = xml[tag_start..j].trim();
        i = j + 1;
        if raw_tag.is_empty() || raw_tag.starts_with('!') {
            continue;
        }
        if let Some(closing) = raw_tag.strip_prefix('/') {
            let local = xml_local_name(closing.trim());
            if local.eq_ignore_ascii_case("Properties") {
                in_properties = false;
                in_prop_display_name = false;
            } else if local.eq_ignore_ascii_case("DisplayName") && in_prop_display_name {
                in_prop_display_name = false;
                let decoded = prop_display_buf.trim().to_string();
                if !decoded.is_empty() && prop_display_raw.is_none() {
                    prop_display_raw = Some(decoded);
                }
                prop_display_buf.clear();
            } else if local.eq_ignore_ascii_case("Application")
                && let Some(app) = cur_app.take()
            {
                apps.push(app);
            }
            continue;
        }
        let self_closing = raw_tag.ends_with('/');
        let inner = raw_tag.strip_suffix('/').unwrap_or(raw_tag).trim();
        let name_end = inner.find(|c: char| c.is_ascii_whitespace()).unwrap_or(inner.len());
        let local = xml_local_name(&inner[..name_end]);
        let attrs = &inner[name_end..];

        if local.eq_ignore_ascii_case("Identity") && info.package_name.is_none() {
            info.package_name = xml_attr(attrs, "Name");
        } else if local.eq_ignore_ascii_case("Properties") && !self_closing {
            in_properties = true;
        } else if in_properties && local.eq_ignore_ascii_case("DisplayName") && !self_closing {
            in_prop_display_name = true;
            prop_display_buf.clear();
        } else if local.eq_ignore_ascii_case("Application") {
            let cand = AppCandidate {
                id: xml_attr(attrs, "Id").unwrap_or_default(),
                executable: xml_attr(attrs, "Executable"),
                ..AppCandidate::default()
            };
            if self_closing {
                apps.push(cand);
            } else {
                cur_app = Some(cand);
            }
        } else if let Some(app) = cur_app.as_mut() {
            if local.eq_ignore_ascii_case("VisualElements") {
                if app.visual_display_name.is_none() {
                    app.visual_display_name = xml_attr(attrs, "DisplayName");
                }
                if app.visual_short_name.is_none() {
                    app.visual_short_name = xml_attr(attrs, "ShortName");
                }
            } else if local.eq_ignore_ascii_case("DefaultTile") {
                if app.visual_short_name.is_none() {
                    app.visual_short_name = xml_attr(attrs, "ShortName");
                }
            } else if local.eq_ignore_ascii_case("ExecutionAlias")
                && let Some(alias) = xml_attr(attrs, "Alias")
                && let Some(stem) = exe_stem(&alias)
                && !app.execution_aliases.iter().any(|s| s.eq_ignore_ascii_case(&stem))
            {
                app.execution_aliases.push(stem);
            }
        }
    }
    if let Some(app) = cur_app.take() {
        apps.push(app);
    }

    let chosen = apps
        .iter()
        .find(|a| !want_app_id.is_empty() && a.id.eq_ignore_ascii_case(want_app_id))
        .or_else(|| (apps.len() == 1).then(|| &apps[0]));
    if let Some(app) = chosen {
        // Package-level `<Properties><DisplayName>` applies cleanly only to single-app packages;
        // injecting it into every `<Application>` of a multi-app suite would cause `Ambiguous` ties.
        if apps.len() == 1 {
            info.properties_display_name = prop_display_raw;
        }
        info.executable = app.executable.clone();
        info.visual_display_name = app.visual_display_name.clone();
        info.visual_short_name = app.visual_short_name.clone();
        info.execution_aliases = app.execution_aliases.clone();
    }
    info
}

/// Normalize an MSIX `ms-resource:` reference to its canonical hierarchical PRI key
/// (e.g. `ms-resource:AppName` -> `Resources/AppName`,
/// `ms-resource:Resources/AppDisplayName` -> `Resources/AppDisplayName`,
/// `ms-resource:AppName/Text` -> `Resources/AppName/Text`,
/// `ms-resource:///ManifestResources/AppName` -> `ManifestResources/AppName`,
/// `ms-resource://Pkg/Resources/AppName/Text` -> `Resources/AppName/Text`).
/// Returns `None` for plain literal strings that do not start with `ms-resource:`.
pub fn ms_resource_key(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    let prefix = trimmed.as_bytes().get(..12)?;
    if !prefix.eq_ignore_ascii_case(b"ms-resource:") || trimmed.len() <= 12 {
        return None;
    }
    let mut rest = trimmed[12..].trim();
    let mut rooted = false;
    if let Some(after_slashes) = rest.strip_prefix("//") {
        // `ms-resource://<package>/<path>` or `ms-resource:///<path>`
        let slash = after_slashes.find('/')?;
        rest = &after_slashes[slash + 1..];
        rooted = true;
    } else if rest.starts_with('/') {
        rooted = true;
    }
    let cleaned = rest.trim_start_matches('/');
    if cleaned.is_empty()
        || cleaned
            .split('/')
            .any(|seg| seg.is_empty() || seg == "." || seg == "..")
        || cleaned.chars().any(char::is_control)
    {
        return None;
    }
    let lower = cleaned.to_ascii_lowercase();
    if lower.starts_with("resources/") || lower.starts_with("files/") || (rooted && cleaned.contains('/')) {
        Some(cleaned.to_string())
    } else {
        Some(format!("Resources/{cleaned}"))
    }
}

/// Build the canonical indirect string URI accepted by Win32 `SHLoadIndirectString`
/// (`@{<PackageFullName>?ms-resource://<PackageName>/<Key>}`).
pub fn canonical_ms_resource_uri(package_full_name: &str, package_name: &str, raw: &str) -> Option<String> {
    let full = package_full_name.trim();
    let pkg = package_name.trim();
    if full.is_empty() || pkg.is_empty() {
        return None;
    }
    let key = ms_resource_key(raw)?;
    Some(format!("@{{{full}?ms-resource://{pkg}/{key}}}"))
}

const MAX_PRI_BYTES: usize = 16 * 1024 * 1024;
const MAX_PRI_SECTIONS: usize = 4096;
const MAX_PRI_SCHEMA_ENTRIES: usize = 65_536;
const MAX_PRI_STRINGS_OUT: usize = 128;
const MAX_PRI_SEGMENT_BYTES: usize = 256;
const MAX_PRI_VALUE_BYTES: usize = 1024;
const MAX_PRI_CANDIDATES_EXAMINED: usize = 65_536;

fn pri_u16(buf: &[u8], off: usize) -> Option<u16> {
    let s = buf.get(off..off.checked_add(2)?)?;
    Some(u16::from_le_bytes([s[0], s[1]]))
}

fn pri_u32(buf: &[u8], off: usize) -> Option<u32> {
    let s = buf.get(off..off.checked_add(4)?)?;
    Some(u32::from_le_bytes([s[0], s[1], s[2], s[3]]))
}

fn decode_utf16le_bounded(raw: &[u8], max_units: usize) -> String {
    let mut units = Vec::with_capacity((raw.len() / 2).min(max_units));
    for chunk in raw.chunks_exact(2).take(max_units) {
        let u = u16::from_le_bytes([chunk[0], chunk[1]]);
        if u == 0 {
            break;
        }
        units.push(u);
    }
    String::from_utf16_lossy(&units)
}

struct PriSection<'a> {
    id: &'a [u8],
    body: &'a [u8],
}

fn pri_trim_id(raw: &[u8]) -> &[u8] {
    let mut end = raw.len();
    while end > 0 && (raw[end - 1] == 0 || raw[end - 1] == b' ') {
        end -= 1;
    }
    &raw[..end]
}

fn parse_pri_sections(data: &[u8]) -> Option<Vec<PriSection<'_>>> {
    if data.len() < 32 || data.len() > MAX_PRI_BYTES || !data.starts_with(b"mrm_pri") {
        return None;
    }
    let toc_off = pri_u32(data, 16)? as usize;
    let data_off = pri_u32(data, 20)? as usize;
    let num_sec = pri_u16(data, 24)? as usize;
    if num_sec == 0 || num_sec > MAX_PRI_SECTIONS {
        return None;
    }
    let toc_end = toc_off.checked_add(num_sec.checked_mul(32)?)?;
    if toc_end > data.len() {
        return None;
    }
    let mut secs = Vec::with_capacity(num_sec);
    let mut ranges: Vec<(usize, usize)> = Vec::with_capacity(num_sec);
    for i in 0..num_sec {
        let off = toc_off + i * 32;
        let id = pri_trim_id(data.get(off..off + 16)?);
        let s_off = pri_u32(data, off + 24)? as usize;
        let s_len = pri_u32(data, off + 28)? as usize;
        let sec_start = data_off.checked_add(s_off)?;
        let sec_end = sec_start.checked_add(s_len)?;
        if sec_end > data.len() {
            return None;
        }
        if s_len > 0 {
            ranges.push((sec_start, sec_end));
        }
        let body = if s_len >= 40 {
            &data[sec_start + 32..sec_end - 8]
        } else {
            &[]
        };
        secs.push(PriSection { id, body });
    }
    // Reject overlapping TOC section ranges to prevent crafted amplification DoS.
    ranges.sort_unstable();
    for pair in ranges.windows(2) {
        if pair[0].1 > pair[1].0 {
            return None;
        }
    }
    Some(secs)
}

struct PriSchema {
    sec_idx: usize,
    unique_name: String,
    checksum: u32,
    items: HashMap<String, u32>,
}

fn parse_pri_schema(
    sec_idx: usize,
    is_ex: bool,
    body: &[u8],
    norm_keys: &[String],
    want_leaves: &[&str],
) -> Option<PriSchema> {
    let min_hdr = if is_ex { 24 } else { 8 };
    if body.len() < min_hdr + 20 {
        return None;
    }
    let num_versions = pri_u16(body, 0)? as usize;
    if num_versions == 0 || num_versions > 64 {
        return None;
    }
    let uniq_len = pri_u16(body, 2)? as usize;
    let disp_len = pri_u16(body, 4)? as usize;
    let extended = is_ex && pri_trim_id(body.get(8..24)?) == b"[def_hnamesx]";
    let versions_base = if is_ex { 24usize } else { 8usize };
    let checksum = pri_u32(body, versions_base + 8)?;
    let names_start = versions_base.checked_add(num_versions.checked_mul(20)?)?;
    let uniq_bytes = uniq_len.checked_mul(2)?;
    let disp_bytes = disp_len.checked_mul(2)?;
    let uniq_end = names_start.checked_add(uniq_bytes)?;
    let names_end = uniq_end.checked_add(disp_bytes)?;
    if names_end > body.len() {
        return None;
    }
    let unique_name = decode_utf16le_bounded(&body[names_start..uniq_end], MAX_PRI_SEGMENT_BYTES)
        .trim()
        .to_string();

    let off = (names_end + 3) & !3;
    let hdr_size = if extended { 28usize } else { 24usize };
    let hdr_end = off.checked_add(hdr_size)?;
    if hdr_end > body.len() {
        return None;
    }
    let num_entries = pri_u32(body, off + 4)? as usize;
    let num_scopes = pri_u32(body, off + 8)? as usize;
    let num_items = pri_u32(body, off + 12)? as usize;
    let unicode_chars = pri_u32(body, off + 16)? as usize;
    if num_entries == 0 || num_entries > MAX_PRI_SCHEMA_ENTRIES {
        return None;
    }
    let u_start = hdr_end
        .checked_add(num_entries.checked_mul(12)?)?
        .checked_add(num_scopes.checked_mul(8)?)?
        .checked_add(num_items.checked_mul(2)?)?;
    let a_start = u_start.checked_add(unicode_chars.checked_mul(2)?)?;
    if a_start > body.len() {
        return None;
    }

    let mut parents = Vec::with_capacity(num_entries);
    let mut flags = Vec::with_capacity(num_entries);
    let mut name_offs = Vec::with_capacity(num_entries);
    let mut item_indices = Vec::with_capacity(num_entries);
    for i in 0..num_entries {
        let cur = hdr_end + i * 12;
        let par = pri_u16(body, cur)? as usize;
        let lo = pri_u16(body, cur + 8)? as usize;
        let idx = pri_u16(body, cur + 10)? as u32;
        let fl = body[cur + 7];
        let hi = (fl & 0x0F) as usize;
        parents.push(par);
        flags.push(fl);
        name_offs.push((hi << 16) | lo);
        item_indices.push(idx);
    }

    let read_segment = |idx: usize| -> Option<String> {
        let fl = flags[idx];
        let no = name_offs[idx];
        if extended && (fl & 0x20) != 0 {
            let start = a_start.checked_add(no)?;
            if start >= body.len() {
                return None;
            }
            let max_end = start.saturating_add(MAX_PRI_SEGMENT_BYTES).min(body.len());
            let slice = &body[start..max_end];
            let end = slice.iter().position(|&b| b == 0).unwrap_or(slice.len());
            Some(String::from_utf8_lossy(&slice[..end]).into_owned())
        } else {
            let start = u_start.checked_add(no.checked_mul(2)?)?;
            if start >= body.len() {
                return None;
            }
            Some(decode_utf16le_bounded(&body[start..], MAX_PRI_SEGMENT_BYTES))
        }
    };

    let mut items = HashMap::new();
    for i in 1..num_entries {
        if (flags[i] & 0x10) != 0 {
            continue; // scope node, not a leaf resource item
        }
        let Some(leaf_seg) = read_segment(i) else {
            continue;
        };
        if leaf_seg.is_empty()
            || !leaf_seg
                .rsplit('/')
                .next()
                .is_some_and(|tail| want_leaves.iter().any(|w| tail.eq_ignore_ascii_case(w)))
        {
            continue;
        }
        let mut parts = vec![leaf_seg];
        let mut p = parents[i];
        let mut depth = 1usize;
        while p > 0 && p < num_entries && depth < 32 {
            if let Some(seg) = read_segment(p)
                && !seg.is_empty()
            {
                parts.push(seg);
            }
            let next = parents[p];
            if next == p || next == 0xFFFF {
                break;
            }
            p = next;
            depth += 1;
        }
        parts.reverse();
        let full_key = parts.join("/").to_ascii_lowercase();
        if norm_keys.iter().any(|k| k == &full_key) {
            items.entry(full_key).or_insert(item_indices[i]);
        }
    }
    (!items.is_empty()).then_some(PriSchema {
        sec_idx,
        unique_name,
        checksum,
        items,
    })
}

fn parse_pri_decision_counts(body: &[u8]) -> Vec<u32> {
    if body.len() < 12 {
        return Vec::new();
    }
    let Some(num_decisions) = pri_u16(body, 6).map(usize::from) else {
        return Vec::new();
    };
    let max_in_body = (body.len() - 12) / 4;
    let count = num_decisions.min(max_in_body);
    let mut counts = Vec::with_capacity(count);
    for i in 0..count {
        let off = 12 + i * 4;
        let Some(n) = pri_u16(body, off + 2) else {
            break;
        };
        counts.push(u32::from(n.max(1)));
    }
    counts
}

fn read_pri_data_item(body: &[u8], item_idx: usize) -> Option<&[u8]> {
    if body.len() < 12 {
        return None;
    }
    let n_short = pri_u16(body, 4)? as usize;
    let n_long = pri_u16(body, 6)? as usize;
    let data_start = 12usize
        .checked_add(n_short.checked_mul(4)?)?
        .checked_add(n_long.checked_mul(8)?)?;
    let (off, len) = if item_idx < n_short {
        let p = 12 + item_idx * 4;
        (pri_u16(body, p)? as usize, pri_u16(body, p + 2)? as usize)
    } else {
        let li = item_idx - n_short;
        if li >= n_long {
            return None;
        }
        let p = 12 + n_short * 4 + li * 8;
        (pri_u32(body, p)? as usize, pri_u32(body, p + 4)? as usize)
    };
    if len > MAX_PRI_VALUE_BYTES {
        return None;
    }
    let start = data_start.checked_add(off)?;
    let end = start.checked_add(len)?;
    body.get(start..end)
}

fn decode_pri_string(raw: &[u8], value_type: u32) -> Option<String> {
    if raw.is_empty() || raw.len() > MAX_PRI_VALUE_BYTES {
        return None;
    }
    let decoded = match value_type {
        // UTF-16LE string
        0 => decode_utf16le_bounded(raw, MAX_PRI_VALUE_BYTES / 2),
        // ASCII (3) or UTF-8 (4) string
        3 | 4 => {
            let end = raw.iter().position(|&b| b == 0).unwrap_or(raw.len());
            String::from_utf8_lossy(&raw[..end]).into_owned()
        }
        _ => return None,
    };
    let trimmed = decoded.trim();
    (!trimmed.is_empty() && !trimmed.chars().any(char::is_control)).then(|| trimmed.to_string())
}

/// Parse an embedded `HierarchicalSchemaReference` inside a split PRI's `[mrm_res_map2_]`
/// returning `(checksum, unique_name)`.
fn parse_schema_ref(ref_bytes: &[u8]) -> Option<(u32, String)> {
    if ref_bytes.len() < 32 {
        return None;
    }
    let checksum = pri_u32(ref_bytes, 8)?;
    let uniq_len = pri_u32(ref_bytes, 20)? as usize;
    let uniq_bytes = uniq_len.checked_mul(2)?;
    let uniq_end = 32usize.checked_add(uniq_bytes)?;
    let uniq_slice = ref_bytes.get(32..uniq_end)?;
    let unique_name = decode_utf16le_bounded(uniq_slice, MAX_PRI_SEGMENT_BYTES)
        .trim()
        .to_string();
    (!unique_name.is_empty()).then_some((checksum, unique_name))
}

fn extract_from_pri_res_map(
    secs: &[PriSection<'_>],
    map_body: &[u8],
    want_items: &[u32],
    budget: &mut usize,
    out: &mut Vec<String>,
) {
    if want_items.is_empty() || map_body.len() < 32 || *budget == 0 || out.len() >= MAX_PRI_STRINGS_OUT {
        return;
    }
    let (
        Some(env_sz),
        Some(schema_ref_sz),
        Some(dec_sec_idx),
        Some(val_type_count),
        Some(grp_map_count),
        Some(grp_count),
        Some(item_info_count),
        Some(cand_count),
        Some(data_sz),
        Some(large_table_len),
    ) = (
        pri_u16(map_body, 0).map(usize::from),
        pri_u16(map_body, 6).map(usize::from),
        pri_u16(map_body, 8).map(usize::from),
        pri_u16(map_body, 10).map(usize::from),
        pri_u16(map_body, 12).map(usize::from),
        pri_u16(map_body, 14).map(usize::from),
        pri_u32(map_body, 16).map(|n| n as usize),
        pri_u32(map_body, 20).map(|n| n as usize),
        pri_u32(map_body, 24).map(|n| n as usize),
        pri_u32(map_body, 28).map(|n| n as usize),
    )
    else {
        return;
    };

    let decision_counts = secs
        .get(dec_sec_idx)
        .filter(|s| s.id == b"[mrm_decn_info]")
        .map(|s| parse_pri_decision_counts(s.body))
        .unwrap_or_default();
    if decision_counts.is_empty() {
        return;
    }

    let Some(mut cur) = 32usize.checked_add(env_sz).and_then(|v| v.checked_add(schema_ref_sz)) else {
        return;
    };
    let Some(val_types_bytes) = val_type_count.checked_mul(8) else {
        return;
    };
    if cur.checked_add(val_types_bytes).is_none_or(|e| e > map_body.len()) {
        return;
    }
    let mut val_types = Vec::with_capacity(val_type_count);
    for i in 0..val_type_count {
        if let Some(vt) = pri_u32(map_body, cur + i * 8 + 4) {
            val_types.push(vt);
        }
    }
    cur += val_types_bytes;

    let Some(grp_map_bytes) = grp_map_count.checked_mul(4) else {
        return;
    };
    let Some(grp_bytes) = grp_count.checked_mul(4) else {
        return;
    };
    let Some(info_bytes) = item_info_count.checked_mul(4) else {
        return;
    };
    let Some(cand_bytes) = cand_count.checked_mul(8) else {
        return;
    };
    let grp_map_base = cur;
    let Some(grp_base) = grp_map_base.checked_add(grp_map_bytes) else {
        return;
    };
    let Some(info_base) = grp_base.checked_add(grp_bytes) else {
        return;
    };
    let Some(cand_base) = info_base.checked_add(info_bytes) else {
        return;
    };
    let Some(embed_base) = cand_base.checked_add(cand_bytes) else {
        return;
    };
    let Some(after_embed) = embed_base.checked_add(data_sz) else {
        return;
    };
    if after_embed > map_body.len() {
        return;
    }

    let collect_candidates = |decision_idx: usize, first_cand: usize, budget: &mut usize, out: &mut Vec<String>| {
        let Some(&cnt) = decision_counts.get(decision_idx) else {
            return;
        };
        let end = first_cand.saturating_add(cnt as usize).min(cand_count);
        for ci in first_cand..end {
            if out.len() >= MAX_PRI_STRINGS_OUT || *budget == 0 {
                break;
            }
            *budget -= 1;
            let co = cand_base + ci * 8;
            let Some(cand) = map_body.get(co..co + 8) else {
                break;
            };
            let ctype = cand[0];
            let vt_idx = cand[1] as usize;
            let Some(&vt) = val_types.get(vt_idx) else {
                continue;
            };
            if !matches!(vt, 0 | 3 | 4) {
                continue;
            }
            let raw = if ctype == 1 {
                let source_file_idx = u16::from_le_bytes([cand[2], cand[3]]);
                if source_file_idx != 0 {
                    continue;
                }
                let data_idx = u16::from_le_bytes([cand[4], cand[5]]) as usize;
                let sec_idx = u16::from_le_bytes([cand[6], cand[7]]) as usize;
                secs.get(sec_idx)
                    .filter(|s| s.id == b"[mrm_dataitem]")
                    .and_then(|s| read_pri_data_item(s.body, data_idx))
            } else if ctype == 0 {
                let len = u16::from_le_bytes([cand[2], cand[3]]) as usize;
                if len > MAX_PRI_VALUE_BYTES {
                    continue;
                }
                let off = u32::from_le_bytes([cand[4], cand[5], cand[6], cand[7]]) as usize;
                embed_base
                    .checked_add(off)
                    .and_then(|s| s.checked_add(len).map(|e| (s, e)))
                    .and_then(|(s, e)| (e <= after_embed).then(|| &map_body[s..e]))
            } else {
                None
            };
            if let Some(bytes) = raw
                && let Some(text) = decode_pri_string(bytes, vt)
            {
                let norm = normalize_exact(&text);
                if !out.iter().any(|existing| normalize_exact(existing) == norm) {
                    out.push(text);
                }
            }
        }
    };

    // 1. Standard 16-bit item-to-group table
    for g in 0..grp_map_count {
        if *budget == 0 || out.len() >= MAX_PRI_STRINGS_OUT {
            break;
        }
        let (Some(first_item), Some(grp_idx)) = (
            pri_u16(map_body, grp_map_base + g * 4).map(u32::from),
            pri_u16(map_body, grp_map_base + g * 4 + 2).map(usize::from),
        ) else {
            break;
        };
        let (count, first_info) = if grp_idx < grp_count {
            let (Some(cnt), Some(fi)) = (
                pri_u16(map_body, grp_base + grp_idx * 4).map(usize::from),
                pri_u16(map_body, grp_base + grp_idx * 4 + 2).map(usize::from),
            ) else {
                continue;
            };
            (cnt, fi)
        } else {
            (1usize, grp_idx - grp_count)
        };
        for &want in want_items {
            if want >= first_item && ((want - first_item) as usize) < count {
                let Some(info_idx) = first_info.checked_add((want - first_item) as usize) else {
                    continue;
                };
                if info_idx >= item_info_count {
                    continue;
                }
                let (Some(dec_idx), Some(first_cand)) = (
                    pri_u16(map_body, info_base + info_idx * 4).map(usize::from),
                    pri_u16(map_body, info_base + info_idx * 4 + 2).map(usize::from),
                ) else {
                    continue;
                };
                collect_candidates(dec_idx, first_cand, budget, out);
            }
        }
    }

    // 2. Extended 32-bit `large_table` (used by large MSIX packages with >65,535 candidates)
    if large_table_len >= 12
        && let Some(lt_end) = after_embed.checked_add(large_table_len)
        && lt_end <= map_body.len()
    {
        let lt = &map_body[after_embed..lt_end];
        if let (Some(lgm), Some(lg), Some(li)) = (
            pri_u32(lt, 0).map(|n| n as usize),
            pri_u32(lt, 4).map(|n| n as usize),
            pri_u32(lt, 8).map(|n| n as usize),
        ) && let Some(lg_base) = lgm.checked_mul(8).and_then(|v| 12usize.checked_add(v))
            && let Some(li_base) = lg.checked_mul(8).and_then(|v| lg_base.checked_add(v))
            && let Some(li_end) = li.checked_mul(8).and_then(|v| li_base.checked_add(v))
            && li_end <= lt.len()
        {
            for g in 0..lgm {
                if *budget == 0 || out.len() >= MAX_PRI_STRINGS_OUT {
                    break;
                }
                let (Some(first_item), Some(grp_idx)) =
                    (pri_u32(lt, 12 + g * 8), pri_u32(lt, 12 + g * 8 + 4).map(|n| n as usize))
                else {
                    break;
                };
                let (count, first_info) = if grp_idx < lg {
                    let (Some(cnt), Some(fi)) = (
                        pri_u32(lt, lg_base + grp_idx * 8).map(|n| n as usize),
                        pri_u32(lt, lg_base + grp_idx * 8 + 4).map(|n| n as usize),
                    ) else {
                        continue;
                    };
                    (cnt, fi)
                } else {
                    (1usize, grp_idx - lg)
                };
                for &want in want_items {
                    if want >= first_item && ((want - first_item) as usize) < count {
                        let Some(info_idx) = first_info.checked_add((want - first_item) as usize) else {
                            continue;
                        };
                        if info_idx >= li {
                            continue;
                        }
                        let (Some(dec_idx), Some(first_cand)) = (
                            pri_u32(lt, li_base + info_idx * 8).map(|n| n as usize),
                            pri_u32(lt, li_base + info_idx * 8 + 4).map(|n| n as usize),
                        ) else {
                            continue;
                        };
                        collect_candidates(dec_idx, first_cand, budget, out);
                    }
                }
            }
        }
    }
}

fn schema_matches_package_name(unique_name: &str, package_name: &str) -> bool {
    let low_u = unique_name.trim().trim_end_matches('/').to_ascii_lowercase();
    let low_p = package_name.trim().to_ascii_lowercase();
    !low_p.is_empty() && (low_u == low_p || low_u == format!("ms-appx://{low_p}"))
}

fn collect_want_items(schema: &PriSchema, norm_keys: &[String]) -> Vec<u32> {
    let mut want = Vec::new();
    for norm in norm_keys {
        if let Some(&idx) = schema.items.get(norm)
            && !want.contains(&idx)
        {
            want.push(idx);
        }
    }
    want
}

/// Extract all localized string values for `keys` across a package's main `resources.pri` and
/// split language PRIs, binding every `[mrm_res_map2_]` strictly to its matching schema section
/// or verified `HierarchicalSchemaReference` (`checksum` + `uniqueName`).
pub fn extract_pri_strings_for_package(
    main_pri: &[u8],
    split_pris: &[&[u8]],
    package_name: Option<&str>,
    keys: &[&str],
) -> Vec<String> {
    if keys.is_empty() {
        return Vec::new();
    }
    let norm_keys: Vec<String> = keys
        .iter()
        .map(|k| k.trim().trim_start_matches('/').to_ascii_lowercase())
        .filter(|k| !k.is_empty())
        .collect();
    if norm_keys.is_empty() {
        return Vec::new();
    }
    let want_leaves: Vec<&str> = norm_keys
        .iter()
        .filter_map(|k| k.rsplit('/').next().filter(|s| !s.is_empty()))
        .collect();
    if want_leaves.is_empty() {
        return Vec::new();
    }
    let Some(main_secs) = parse_pri_sections(main_pri) else {
        return Vec::new();
    };
    let all_schemas: Vec<PriSchema> = main_secs
        .iter()
        .enumerate()
        .filter_map(|(idx, s)| {
            if s.id == b"[mrm_hschemaex]" {
                parse_pri_schema(idx, true, s.body, &norm_keys, &want_leaves)
            } else if s.id == b"[mrm_hschema]" {
                parse_pri_schema(idx, false, s.body, &norm_keys, &want_leaves)
            } else {
                None
            }
        })
        .collect();
    if all_schemas.is_empty() {
        return Vec::new();
    }

    // Prefer the schema matching `package_name` (when present and matching any key),
    // otherwise all schemas that contain at least one requested key.
    let mut matched: Vec<(&PriSchema, Vec<u32>)> = all_schemas
        .iter()
        .filter_map(|s| {
            let want = collect_want_items(s, &norm_keys);
            (!want.is_empty()).then_some((s, want))
        })
        .collect();
    if matched.is_empty() {
        return Vec::new();
    }
    if matched.len() > 1
        && let Some(pkg) = package_name
    {
        let pkg_matched: Vec<(&PriSchema, Vec<u32>)> = matched
            .iter()
            .filter(|(s, _)| schema_matches_package_name(&s.unique_name, pkg))
            .cloned()
            .collect();
        if !pkg_matched.is_empty() {
            matched = pkg_matched;
        }
    }

    let mut out = Vec::new();
    let mut budget = MAX_PRI_CANDIDATES_EXAMINED;

    // 1. Main PRI: query ONLY `[mrm_res_map2_]` sections whose `schema_sec` equals the matched schema.
    for (schema, want_items) in &matched {
        for sec in &main_secs {
            if budget == 0 || out.len() >= MAX_PRI_STRINGS_OUT {
                break;
            }
            if sec.id == b"[mrm_res_map2_]" && pri_u16(sec.body, 4).map(usize::from) == Some(schema.sec_idx) {
                extract_from_pri_res_map(&main_secs, sec.body, want_items, &mut budget, &mut out);
            }
        }
    }

    // 2. Split PRIs: bind strictly via local schema at `schema_sec` OR verified `HierarchicalSchemaReference`.
    for split_bytes in split_pris {
        if budget == 0 || out.len() >= MAX_PRI_STRINGS_OUT {
            break;
        }
        let Some(split_secs) = parse_pri_sections(split_bytes) else {
            continue;
        };
        let split_schemas: HashMap<usize, PriSchema> = split_secs
            .iter()
            .enumerate()
            .filter_map(|(idx, s)| {
                let parsed = if s.id == b"[mrm_hschemaex]" {
                    parse_pri_schema(idx, true, s.body, &norm_keys, &want_leaves)
                } else if s.id == b"[mrm_hschema]" {
                    parse_pri_schema(idx, false, s.body, &norm_keys, &want_leaves)
                } else {
                    None
                };
                parsed.map(|p| (idx, p))
            })
            .collect();

        for sec in &split_secs {
            if budget == 0 || out.len() >= MAX_PRI_STRINGS_OUT {
                break;
            }
            if sec.id != b"[mrm_res_map2_]" || sec.body.len() < 32 {
                continue;
            }
            let Some(env_sz) = pri_u16(sec.body, 0).map(usize::from) else {
                continue;
            };
            let Some(schema_sec) = pri_u16(sec.body, 4).map(usize::from) else {
                continue;
            };
            let Some(schema_ref_sz) = pri_u16(sec.body, 6).map(usize::from) else {
                continue;
            };

            if let Some(local_schema) = split_schemas.get(&schema_sec) {
                let compatible = matched.iter().any(|(ms, _)| {
                    (!local_schema.unique_name.is_empty()
                        && local_schema.unique_name.eq_ignore_ascii_case(&ms.unique_name))
                        || (ms.checksum != 0 && local_schema.checksum == ms.checksum)
                });
                if compatible {
                    let local_want = collect_want_items(local_schema, &norm_keys);
                    if !local_want.is_empty() {
                        extract_from_pri_res_map(&split_secs, sec.body, &local_want, &mut budget, &mut out);
                    }
                }
            } else if schema_ref_sz >= 32
                && let Some(ref_start) = 32usize.checked_add(env_sz)
                && let Some(ref_end) = ref_start.checked_add(schema_ref_sz)
                && let Some(ref_slice) = sec.body.get(ref_start..ref_end)
                && let Some((ref_checksum, ref_uniq)) = parse_schema_ref(ref_slice)
            {
                for (ms, want_items) in &matched {
                    let name_ok = !ms.unique_name.is_empty() && ref_uniq.eq_ignore_ascii_case(&ms.unique_name);
                    let sum_ok = ms.checksum == 0 || ref_checksum == ms.checksum;
                    if name_ok && sum_ok {
                        extract_from_pri_res_map(&split_secs, sec.body, want_items, &mut budget, &mut out);
                    }
                }
            }
        }
    }
    out
}

/// Convenience wrapper over `extract_pri_strings_for_package` with no package-name filter.
pub fn extract_pri_strings_for_keys(main_pri: &[u8], split_pris: &[&[u8]], keys: &[&str]) -> Vec<String> {
    extract_pri_strings_for_package(main_pri, split_pris, None, keys)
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
            push_unique_ci(&mut primary[pos].localized_display_names, item.localized_display_names);
            push_unique_ci(&mut primary[pos].alias_stems, item.alias_stems);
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
    let lower = file.to_ascii_lowercase();
    let stem = lower.strip_suffix(".exe").unwrap_or(&lower);
    (!stem.is_empty()).then(|| stem.to_string())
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
        let idx = lower.find(".exe")?;
        let end = idx + 4;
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
    let q_stem = normalize_exe_name(query);
    let entry_matches_process = |entry: &CatalogEntry| -> bool {
        if let (Some(aumid), Some(pid_aumid)) = (entry.aumid.as_deref(), package_app_id) {
            return pid_aumid.eq_ignore_ascii_case(aumid);
        }
        if let Some(path) = entry.exe_path.as_deref() {
            return same_app_image(path, image_path);
        }
        entry
            .exe_stem
            .as_deref()
            .is_some_and(|stem| exe_matches(image_path, stem))
    };
    if !q_stem.is_empty()
        && catalog.iter().any(|entry| {
            entry_matches_process(entry)
                && entry
                    .alias_stems
                    .iter()
                    .any(|alias| alias.eq_ignore_ascii_case(&q_stem))
        })
    {
        return Some(MatchTier::Identity);
    }
    // 2. Localized tier: PE FileDescription or exact match on dynamic `shell:AppsFolder` / MSIX localized names.
    if version.file_description.as_deref().is_some_and(|d| exact_eq(d, &q)) {
        return Some(MatchTier::Localized);
    }
    for entry in catalog {
        let name_matches =
            exact_eq(&entry.display_name, &q) || entry.localized_display_names.iter().any(|d| exact_eq(d, &q));
        if name_matches && entry_matches_process(entry) {
            return Some(MatchTier::Localized);
        }
    }
    None
}

/// Multi-locale running-process classifier aligned 1:1 with `lookup_catalog`:
/// - `Identity`: executable filename/stem, AUMID or `short_package_name`, official execution /
///   `App Paths` alias stems, multi-locale PE `ProductName`, or system default browser (`http\UserChoice`).
/// - `Localized`: exact `shell:AppsFolder` / MSIX multi-locale display name or multi-locale PE `FileDescription`.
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
    let q_stem = normalize_exe_name(query);
    let entry_matches_process = |entry: &CatalogEntry| -> bool {
        if let (Some(aumid), Some(pid_aumid)) = (entry.aumid.as_deref(), package_app_id) {
            return pid_aumid.eq_ignore_ascii_case(aumid);
        }
        if let Some(path) = entry.exe_path.as_deref() {
            return same_app_image(path, image_path);
        }
        entry
            .exe_stem
            .as_deref()
            .is_some_and(|stem| exe_matches(image_path, stem))
    };
    if !q_stem.is_empty()
        && catalog.iter().any(|entry| {
            entry_matches_process(entry)
                && entry
                    .alias_stems
                    .iter()
                    .any(|alias| alias.eq_ignore_ascii_case(&q_stem))
        })
    {
        return Some(MatchTier::Identity);
    }
    if file_descriptions.iter().any(|d| exact_eq(d, &q)) {
        return Some(MatchTier::Localized);
    }
    for entry in catalog {
        let name_matches =
            exact_eq(&entry.display_name, &q) || entry.localized_display_names.iter().any(|d| exact_eq(d, &q));
        if name_matches && entry_matches_process(entry) {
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
            || (!q_stem.is_empty()
                && entry
                    .alias_stems
                    .iter()
                    .any(|alias| alias.eq_ignore_ascii_case(&q_stem)))
            || entry.exe_path.as_deref().is_some_and(|p| {
                p.rsplit(['\\', '/'])
                    .next()
                    .is_some_and(|file| file.eq_ignore_ascii_case(trimmed))
            })
            || entry.product_names.iter().any(|p| exact_eq(p, &q));
        if is_identity {
            identity_hits.push((target, entry.source));
        } else if exact_eq(&entry.display_name, &q)
            || entry.localized_display_names.iter().any(|d| exact_eq(d, &q))
            || entry.file_descriptions.iter().any(|d| exact_eq(d, &q))
        {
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
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "样例网盘".into(),
                exe_path: Some(r"C:\Program Files\SampleDrive\SampleDrive.exe".into()),
                exe_stem: Some("sampledrive".into()),
                aumid: None,
                product_names: vec!["Sample Drive".into()],
                file_descriptions: vec![],
                source: CatalogSource::AppsFolder,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "Sample Browser".into(),
                exe_path: Some(r"C:\Program Files\SampleBrowser\sbrowser.exe".into()),
                exe_stem: Some("sbrowser".into()),
                aumid: None,
                product_names: vec!["Sample Browser".into()],
                file_descriptions: vec![],
                source: CatalogSource::AppsFolder,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "Alt Browser".into(),
                exe_path: Some(r"C:\Program Files\AltBrowser\altbrowser.exe".into()),
                exe_stem: Some("altbrowser".into()),
                aumid: None,
                product_names: vec!["Alt Browser".into()],
                file_descriptions: vec![],
                source: CatalogSource::AppsFolder,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "样例记事".into(),
                exe_path: None,
                exe_stem: None,
                aumid: Some("Example.SampleNotes_8wekyb3d8bbwe!App".into()),
                product_names: vec![],
                file_descriptions: vec![],
                source: CatalogSource::AppsFolder,
                ..CatalogEntry::default()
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
                let localized_display_names: Vec<String> = item
                    .get("localized_display_names")
                    .and_then(|v| v.as_object())
                    .map(|obj| obj.values().filter_map(|v| v.as_str().map(str::to_string)).collect())
                    .unwrap_or_default();
                let entry = CatalogEntry {
                    display_name: item["display_name"].as_str().unwrap().to_string(),
                    localized_display_names,
                    exe_path: item["exe_path"].as_str().map(str::to_string),
                    exe_stem: item["exe_stem"].as_str().map(str::to_string),
                    alias_stems: Vec::new(),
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
                ..CatalogEntry::default()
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
                ..CatalogEntry::default()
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
                ..CatalogEntry::default()
            },
            // Matching exe_path against primary entry that ALSO carries aumid -> MUST merge, never duplicate!
            CatalogEntry {
                display_name: "MSPaint AppPath".into(),
                exe_path: Some(r"C:\Program Files\WindowsApps\SamplePaint\mspaint.exe".into()),
                exe_stem: Some("mspaint".into()),
                alias_stems: vec!["pbrush".into()],
                aumid: None,
                product_names: vec!["画图".into()],
                file_descriptions: vec!["Paint App".into()],
                source: CatalogSource::AppPaths,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "Extra Tool".into(),
                exe_path: Some(r"C:\Apps\Extra\extra.exe".into()),
                exe_stem: Some("extra".into()),
                aumid: None,
                product_names: vec!["Extra Tool".into()],
                file_descriptions: vec![],
                source: CatalogSource::AppPaths,
                ..CatalogEntry::default()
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
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "画图".into(),
                exe_path: Some(r"C:\Windows\System32\mspaint.exe".into()),
                exe_stem: Some("mspaint".into()),
                aumid: None,
                product_names: vec!["Paint".into(), "画图".into()],
                file_descriptions: vec!["画图".into()],
                source: CatalogSource::AppPaths,
                ..CatalogEntry::default()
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

    #[test]
    fn msix_localized_display_names_and_alias_stems_respect_tier_precedence_and_ties() {
        let calc = CatalogEntry {
            display_name: "Calculator".into(),
            localized_display_names: vec!["Calculator".into(), "计算器".into(), "Windows 计算器".into()],
            exe_path: Some(r"C:\Program Files\WindowsApps\SampleCalc\CalculatorApp.exe".into()),
            exe_stem: Some("calculatorapp".into()),
            alias_stems: vec!["calc".into()],
            aumid: Some("Example.SampleCalc_8wekyb3d8bbwe!App".into()),
            product_names: vec!["Sample Calculator".into()],
            file_descriptions: vec!["Calculator".into()],
            source: CatalogSource::AppsFolder,
        };
        let term = CatalogEntry {
            display_name: "Terminal".into(),
            localized_display_names: vec!["Terminal".into(), "终端".into()],
            exe_path: Some(r"C:\Program Files\WindowsApps\SampleTerm\WindowsTerminal.exe".into()),
            exe_stem: Some("windowsterminal".into()),
            alias_stems: vec!["wt".into()],
            aumid: Some("Example.SampleTerm_8wekyb3d8bbwe!App".into()),
            product_names: vec![],
            file_descriptions: vec![],
            source: CatalogSource::AppsFolder,
        };
        let cat = vec![calc.clone(), term.clone()];

        // Localized multilingual names resolve cleanly on opposite-locale OS.
        assert_eq!(
            lookup_catalog("计算器", &cat, None),
            CatalogLookup::Found(ResolvedTarget::Packaged("Example.SampleCalc_8wekyb3d8bbwe!App".into()))
        );
        assert_eq!(
            lookup_catalog("终端", &cat, None),
            CatalogLookup::Found(ResolvedTarget::Packaged("Example.SampleTerm_8wekyb3d8bbwe!App".into()))
        );
        // Official execution alias stems match at Identity tier (with or without `.exe`).
        assert_eq!(
            lookup_catalog("wt", &cat, None),
            CatalogLookup::Found(ResolvedTarget::Packaged("Example.SampleTerm_8wekyb3d8bbwe!App".into()))
        );
        assert_eq!(
            lookup_catalog("wt.exe", &cat, None),
            CatalogLookup::Found(ResolvedTarget::Packaged("Example.SampleTerm_8wekyb3d8bbwe!App".into()))
        );
        // Running process classification honors both localized_display_names (Localized) and alias_stems (Identity).
        assert_eq!(
            classify_process_multi(
                "计算器",
                r"C:\Program Files\WindowsApps\SampleCalc\CalculatorApp.exe",
                Some("Example.SampleCalc_8wekyb3d8bbwe!App"),
                &[],
                &[],
                None,
                &cat,
            ),
            Some(MatchTier::Localized)
        );
        assert_eq!(
            classify_process_multi(
                "wt",
                r"C:\Program Files\WindowsApps\SampleTerm\WindowsTerminal.exe",
                Some("Example.SampleTerm_8wekyb3d8bbwe!App"),
                &[],
                &["wt".into()],
                None,
                &cat,
            ),
            Some(MatchTier::Identity)
        );
        // Identity strictly beats localized_display_names.
        let alias_conflict = vec![
            CatalogEntry {
                display_name: "Other".into(),
                localized_display_names: vec!["wt".into()],
                exe_path: Some(r"C:\Apps\Other\other.exe".into()),
                exe_stem: Some("other".into()),
                source: CatalogSource::AppsFolder,
                ..CatalogEntry::default()
            },
            term,
        ];
        assert_eq!(
            lookup_catalog("wt", &alias_conflict, None),
            CatalogLookup::Found(ResolvedTarget::Packaged("Example.SampleTerm_8wekyb3d8bbwe!App".into()))
        );
        // Ties on localized_display_names fail closed as Ambiguous.
        let loc_tie = vec![
            calc,
            CatalogEntry {
                display_name: "Alt Calc".into(),
                localized_display_names: vec!["计算器".into()],
                exe_path: Some(r"C:\Apps\AltCalc\altcalc.exe".into()),
                exe_stem: Some("altcalc".into()),
                source: CatalogSource::AppsFolder,
                ..CatalogEntry::default()
            },
        ];
        assert_eq!(lookup_catalog("计算器", &loc_tie, None), CatalogLookup::Ambiguous);
    }

    #[test]
    fn parses_appx_manifest_and_canonicalizes_ms_resource_uris() {
        // Multi-application package: selects matching Application Id and suppresses
        // package-level `<Properties><DisplayName>` so sibling apps cannot collide (`Ambiguous`).
        let multi_xml = r#"<?xml version="1.0" encoding="utf-8"?>
<Package xmlns="http://schemas.microsoft.com/appx/manifest/foundation/windows10"
         xmlns:uap="http://schemas.microsoft.com/appx/manifest/uap/windows10"
         xmlns:uap3="http://schemas.microsoft.com/appx/manifest/uap/windows10/3"
         xmlns:desktop="http://schemas.microsoft.com/appx/manifest/desktop/windows10">
  <!-- comment with <Application Id="Fake"/> -->
  <Identity Name="Example.SampleSuite" Version="1.0.0.0"/>
  <Properties>
    <DisplayName>ms-resource:Resources/SuiteName</DisplayName>
  </Properties>
  <Applications>
    <Application Id="Helper" Executable="Helper.exe">
      <uap:VisualElements DisplayName="Helper &amp; Tool"/>
    </Application>
    <Application Id="App" Executable="PaintApp\mspaint.exe">
      <uap:VisualElements DisplayName="ms-resource:AppDisplayName">
        <uap:DefaultTile ShortName="Paint &amp;lt; Draw &#38; Edit"/>
      </uap:VisualElements>
      <Extensions>
        <uap3:Extension Category="windows.appExecutionAlias">
          <uap3:AppExecutionAlias>
            <desktop:ExecutionAlias Alias="mspaint.exe"/>
            <desktop:ExecutionAlias Alias="PBrush.Exe"/>
          </uap3:AppExecutionAlias>
        </uap3:Extension>
      </Extensions>
    </Application>
  </Applications>
</Package>"#;

        let multi = parse_appx_manifest(multi_xml, "App");
        assert_eq!(multi.package_name.as_deref(), Some("Example.SampleSuite"));
        assert_eq!(multi.properties_display_name, None);
        assert_eq!(multi.executable.as_deref(), Some(r"PaintApp\mspaint.exe"));
        assert_eq!(multi.visual_display_name.as_deref(), Some("ms-resource:AppDisplayName"));
        // Single-pass entity decode: `&amp;lt;` -> `&lt;` (NOT `<`), `&#38;` -> `&`.
        assert_eq!(multi.visual_short_name.as_deref(), Some("Paint &lt; Draw & Edit"));
        assert_eq!(multi.execution_aliases, vec!["mspaint", "pbrush"]);

        // Single-application package: preserves `<Properties><DisplayName>` including raw CDATA
        // (must NOT entity-decode CDATA) alongside decoded normal text nodes.
        let single_xml = r#"<?xml version="1.0" encoding="utf-8"?>
<Package>
  <Identity Name="Example.SampleCalc" Version="1.0.0.0"/>
  <Properties>
    <DisplayName><![CDATA[Bob's &amp; > Calc]]> &amp; Co</DisplayName>
  </Properties>
  <Applications>
    <Application Id="App" Executable="Calc.Exe">
      <uap:VisualElements DisplayName="ms-resource:AppName"/>
    </Application>
  </Applications>
</Package>"#;
        let single = parse_appx_manifest(single_xml, "App");
        assert_eq!(
            single.properties_display_name.as_deref(),
            Some("Bob's &amp; > Calc & Co")
        );
        assert_eq!(single.executable.as_deref(), Some("Calc.Exe"));

        // Mixed-case `.Exe` strips cleanly in `exe_stem`.
        assert_eq!(exe_stem(r"C:\Apps\Wt.Exe").as_deref(), Some("wt"));
        assert_eq!(exe_stem("PBrush.EXE").as_deref(), Some("pbrush"));

        // P0 regression: non-ASCII literal display names whose UTF-8 byte 12 falls inside a
        // multibyte char MUST return `None` without panicking.
        for non_ascii in [
            "QQ音乐客户端",
            "B站客户端下载器",
            "7-Zip 文件管理器",
            "计算器与单位换算工具",
        ] {
            assert_eq!(ms_resource_key(non_ascii), None, "must not panic on {non_ascii}");
        }

        assert_eq!(
            ms_resource_key("ms-resource:AppName").as_deref(),
            Some("Resources/AppName")
        );
        assert_eq!(
            ms_resource_key("ms-resource:AppName/Text").as_deref(),
            Some("Resources/AppName/Text")
        );
        assert_eq!(
            ms_resource_key("ms-resource:Resources/AppDisplayName").as_deref(),
            Some("Resources/AppDisplayName")
        );
        assert_eq!(
            ms_resource_key("ms-resource:///Resources/AppName/Text").as_deref(),
            Some("Resources/AppName/Text")
        );
        assert_eq!(
            ms_resource_key("ms-resource:///ManifestResources/AppName").as_deref(),
            Some("ManifestResources/AppName")
        );
        assert_eq!(
            ms_resource_key("ms-resource://Example.Pkg/Resources/DisplayName").as_deref(),
            Some("Resources/DisplayName")
        );
        assert_eq!(ms_resource_key("Literal App Name"), None);
        assert_eq!(ms_resource_key("ms-resource:../escape"), None);

        assert_eq!(
            canonical_ms_resource_uri(
                "Example.SamplePaint_1.0.0.0_x64__8wekyb3d8bbwe",
                "Example.SamplePaint",
                "ms-resource:AppDisplayName"
            )
            .as_deref(),
            Some(
                "@{Example.SamplePaint_1.0.0.0_x64__8wekyb3d8bbwe?ms-resource://Example.SamplePaint/Resources/AppDisplayName}"
            )
        );
    }

    #[test]
    fn classify_process_never_cross_contaminates_shared_host_or_same_exe_name() {
        // Two multi-app AUMIDs sharing `SharedHost.exe` + two desktop apps sharing `tool.exe`.
        let cat = vec![
            CatalogEntry {
                display_name: "Host Alpha".into(),
                localized_display_names: vec!["阿尔法".into()],
                exe_path: Some(r"C:\Program Files\WindowsApps\Suite\SharedHost.exe".into()),
                exe_stem: Some("sharedhost".into()),
                alias_stems: vec!["alpha".into()],
                aumid: Some("Example.Suite_8wekyb3d8bbwe!Alpha".into()),
                source: CatalogSource::AppsFolder,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "Host Beta".into(),
                localized_display_names: vec!["贝塔".into()],
                exe_path: Some(r"C:\Program Files\WindowsApps\Suite\SharedHost.exe".into()),
                exe_stem: Some("sharedhost".into()),
                alias_stems: vec!["beta".into()],
                aumid: Some("Example.Suite_8wekyb3d8bbwe!Beta".into()),
                source: CatalogSource::AppsFolder,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "DirA Tool".into(),
                localized_display_names: vec!["甲工具".into()],
                exe_path: Some(r"C:\DirA\tool.exe".into()),
                exe_stem: Some("tool".into()),
                alias_stems: vec!["atool".into()],
                source: CatalogSource::AppsFolder,
                ..CatalogEntry::default()
            },
            CatalogEntry {
                display_name: "DirB Tool".into(),
                localized_display_names: vec!["乙工具".into()],
                exe_path: Some(r"C:\DirB\tool.exe".into()),
                exe_stem: Some("tool".into()),
                alias_stems: vec!["btool".into()],
                source: CatalogSource::AppsFolder,
                ..CatalogEntry::default()
            },
        ];

        // Running Beta AUMID MUST NOT match Alpha's localized name or alias stem despite same exe!
        assert_eq!(
            classify_process(
                "阿尔法",
                r"C:\Program Files\WindowsApps\Suite\SharedHost.exe",
                Some("Example.Suite_8wekyb3d8bbwe!Beta"),
                &VersionNames::default(),
                None,
                &cat,
            ),
            None
        );
        assert_eq!(
            classify_process_multi(
                "alpha",
                r"C:\Program Files\WindowsApps\Suite\SharedHost.exe",
                Some("Example.Suite_8wekyb3d8bbwe!Beta"),
                &[],
                &[],
                None,
                &cat,
            ),
            None
        );
        assert_eq!(
            classify_process_multi(
                "贝塔",
                r"C:\Program Files\WindowsApps\Suite\SharedHost.exe",
                Some("Example.Suite_8wekyb3d8bbwe!Beta"),
                &[],
                &[],
                None,
                &cat,
            ),
            Some(MatchTier::Localized)
        );
        // Running `C:\DirB\tool.exe` MUST NOT match `C:\DirA\tool.exe`'s alias or localized name!
        assert_eq!(
            classify_process("atool", r"C:\DirB\tool.exe", None, &VersionNames::default(), None, &cat,),
            None
        );
        assert_eq!(
            classify_process_multi("甲工具", r"C:\DirB\tool.exe", None, &[], &[], None, &cat,),
            None
        );
        assert_eq!(
            classify_process_multi("btool", r"C:\DirB\tool.exe", None, &[], &[], None, &cat,),
            Some(MatchTier::Identity)
        );
    }

    struct SyntheticPriOpts<'a> {
        include_schema: bool,
        schema_unique_name: &'a str,
        schema_checksum: u32,
        schema_extended: bool,
        schema_num_versions: u16,
        item_name: &'a str,
        item_idx: u16,
        include_extra_xaml_schema: bool,
        schema_ref: Option<(u32, &'a str)>,
        value_utf16: Option<&'a str>,
        value_utf8: Option<&'a str>,
        use_large_table: bool,
        source_file_idx: u16,
        decision_idx: u16,
    }

    impl<'a> Default for SyntheticPriOpts<'a> {
        fn default() -> Self {
            Self {
                include_schema: true,
                schema_unique_name: "ms-appx://test/",
                schema_checksum: 0x1234_5678,
                schema_extended: true,
                schema_num_versions: 1,
                item_name: "AppName",
                item_idx: 0,
                include_extra_xaml_schema: false,
                schema_ref: None,
                value_utf16: None,
                value_utf8: None,
                use_large_table: false,
                source_file_idx: 0,
                decision_idx: 1,
            }
        }
    }

    fn wrap_pri_section(id16: &[u8; 16], body: &[u8]) -> Vec<u8> {
        let mut pad_body = body.to_vec();
        while pad_body.len() % 8 != 0 {
            pad_body.push(0);
        }
        let total_len = (32 + pad_body.len() + 8) as u32;
        let mut out = Vec::with_capacity(total_len as usize);
        out.extend_from_slice(id16);
        out.extend_from_slice(&0u32.to_le_bytes()); // qualifier
        out.extend_from_slice(&0u16.to_le_bytes()); // flags
        out.extend_from_slice(&0u16.to_le_bytes()); // sec_flags
        out.extend_from_slice(&total_len.to_le_bytes());
        out.extend_from_slice(&0u32.to_le_bytes()); // reserved
        out.extend_from_slice(&pad_body);
        out.extend_from_slice(&0xDEF5FADEu32.to_le_bytes());
        out.extend_from_slice(&total_len.to_le_bytes());
        out
    }

    fn build_schema_section(
        unique_name: &str,
        checksum: u32,
        extended: bool,
        num_versions: u16,
        item_name: &str,
        item_idx: u16,
    ) -> Vec<u8> {
        let uniq: Vec<u16> = format!("{unique_name}\0").encode_utf16().collect();
        let disp: Vec<u16> = "test\0".encode_utf16().collect();
        let mut body = Vec::new();
        body.extend_from_slice(&num_versions.to_le_bytes());
        body.extend_from_slice(&(uniq.len() as u16).to_le_bytes());
        body.extend_from_slice(&(disp.len() as u16).to_le_bytes());
        body.extend_from_slice(&0u16.to_le_bytes());
        if extended {
            body.extend_from_slice(b"[def_hnamesx]  \0");
        }
        for vi in 0..num_versions {
            let mut ver = [0u8; 20];
            if vi == 0 {
                ver[8..12].copy_from_slice(&checksum.to_le_bytes());
            }
            body.extend_from_slice(&ver);
        }
        for u in &uniq {
            body.extend_from_slice(&u.to_le_bytes());
        }
        for u in &disp {
            body.extend_from_slice(&u.to_le_bytes());
        }
        while body.len() % 4 != 0 {
            body.push(0);
        }
        if extended {
            let mut ascii_pool = Vec::new();
            ascii_pool.push(0);
            let res_off = ascii_pool.len() as u16;
            ascii_pool.extend_from_slice(b"Resources\0");
            let item_off = ascii_pool.len() as u16;
            ascii_pool.extend_from_slice(item_name.as_bytes());
            ascii_pool.push(0);
            for v in [17u32, 3, 2, 1, 0, 0, ascii_pool.len() as u32] {
                body.extend_from_slice(&v.to_le_bytes());
            }
            // node 0: root scope
            body.extend_from_slice(&[0, 0, 0, 0, 0, 0, 0, 0x10, 0, 0, 0, 0]);
            // node 1: Resources scope (ASCII + scope)
            body.extend_from_slice(&0u16.to_le_bytes());
            body.extend_from_slice(&9u16.to_le_bytes());
            body.extend_from_slice(&('R' as u16).to_le_bytes());
            body.push(9);
            body.push(0x30);
            body.extend_from_slice(&res_off.to_le_bytes());
            body.extend_from_slice(&1u16.to_le_bytes());
            // node 2: leaf item (ASCII)
            body.extend_from_slice(&1u16.to_le_bytes());
            body.extend_from_slice(&(10 + item_name.len() as u16).to_le_bytes());
            body.extend_from_slice(&(item_name.as_bytes()[0] as u16).to_le_bytes());
            body.push(item_name.len() as u8);
            body.push(0x20);
            body.extend_from_slice(&item_off.to_le_bytes());
            body.extend_from_slice(&item_idx.to_le_bytes());
            body.extend_from_slice(&[0u8; 18]);
            body.extend_from_slice(&ascii_pool);
            wrap_pri_section(b"[mrm_hschemaex] ", &body)
        } else {
            // Non-extended `[mrm_hschema]` (24-byte header + UTF-16 pool).
            let mut u16_pool: Vec<u16> = vec![0];
            let res_off = u16_pool.len() as u16;
            u16_pool.extend("Resources\0".encode_utf16());
            let item_off = u16_pool.len() as u16;
            u16_pool.extend(format!("{item_name}\0").encode_utf16());
            for v in [17u32, 3, 2, 1, u16_pool.len() as u32, 0] {
                body.extend_from_slice(&v.to_le_bytes());
            }
            // node 0: root scope
            body.extend_from_slice(&[0, 0, 0, 0, 0, 0, 0, 0x10, 0, 0, 0, 0]);
            // node 1: Resources scope (UTF-16 + scope)
            body.extend_from_slice(&0u16.to_le_bytes());
            body.extend_from_slice(&9u16.to_le_bytes());
            body.extend_from_slice(&('R' as u16).to_le_bytes());
            body.push(9);
            body.push(0x10);
            body.extend_from_slice(&res_off.to_le_bytes());
            body.extend_from_slice(&1u16.to_le_bytes());
            // node 2: leaf item (UTF-16)
            body.extend_from_slice(&1u16.to_le_bytes());
            body.extend_from_slice(&(10 + item_name.len() as u16).to_le_bytes());
            body.extend_from_slice(&(item_name.as_bytes()[0] as u16).to_le_bytes());
            body.push(item_name.len() as u8);
            body.push(0x00);
            body.extend_from_slice(&item_off.to_le_bytes());
            body.extend_from_slice(&item_idx.to_le_bytes());
            body.extend_from_slice(&[0u8; 18]);
            for u in &u16_pool {
                body.extend_from_slice(&u.to_le_bytes());
            }
            wrap_pri_section(b"[mrm_hschema]  \0", &body)
        }
    }

    fn build_synthetic_pri_ex(opts: SyntheticPriOpts<'_>) -> Vec<u8> {
        let mut secs: Vec<Vec<u8>> = Vec::new();
        // sec 0: [mrm_decn_info] with 2 decisions (decision 0 -> 1 cand, decision 1 -> n_cands)
        let mut n_cands = 0u16;
        if opts.value_utf16.is_some() {
            n_cands += 1;
        }
        if opts.value_utf8.is_some() {
            n_cands += 1;
        }
        let mut decn = Vec::new();
        for v in [0u16, 0, n_cands.max(1), 2, n_cands.max(1), 0] {
            decn.extend_from_slice(&v.to_le_bytes());
        }
        decn.extend_from_slice(&0u16.to_le_bytes());
        decn.extend_from_slice(&0u16.to_le_bytes());
        decn.extend_from_slice(&0u16.to_le_bytes());
        decn.extend_from_slice(&n_cands.max(1).to_le_bytes());
        secs.push(wrap_pri_section(b"[mrm_decn_info]\0", &decn));

        // Optional leading unrelated schema (e.g. Microsoft.UI.Xaml) to test multi-schema binding.
        if opts.include_extra_xaml_schema {
            secs.push(build_schema_section(
                "ms-appx://Microsoft.UI.Xaml/",
                0xAAAA_BBBB,
                true,
                1,
                "AppName",
                99,
            ));
        }

        let schema_sec_idx = secs.len() as u16;
        if opts.include_schema {
            secs.push(build_schema_section(
                opts.schema_unique_name,
                opts.schema_checksum,
                opts.schema_extended,
                opts.schema_num_versions,
                opts.item_name,
                opts.item_idx,
            ));
        }

        // DataItem section
        let data_sec_idx = secs.len() as u16;
        let mut data_blobs: Vec<Vec<u8>> = Vec::new();
        let mut cand_vt: Vec<u8> = Vec::new();
        if let Some(s) = opts.value_utf16 {
            let mut b = Vec::new();
            for u in s.encode_utf16() {
                b.extend_from_slice(&u.to_le_bytes());
            }
            b.extend_from_slice(&0u16.to_le_bytes());
            data_blobs.push(b);
            cand_vt.push(0);
        }
        if let Some(s) = opts.value_utf8 {
            let mut b = s.as_bytes().to_vec();
            b.push(0);
            data_blobs.push(b);
            cand_vt.push(1);
        }
        let mut di = Vec::new();
        di.extend_from_slice(&0u32.to_le_bytes());
        di.extend_from_slice(&(data_blobs.len() as u16).to_le_bytes());
        di.extend_from_slice(&0u16.to_le_bytes());
        let total_blob: u32 = data_blobs.iter().map(|b| b.len() as u32).sum();
        di.extend_from_slice(&total_blob.to_le_bytes());
        let mut off = 0u16;
        for b in &data_blobs {
            di.extend_from_slice(&off.to_le_bytes());
            di.extend_from_slice(&(b.len() as u16).to_le_bytes());
            off += b.len() as u16;
        }
        for b in &data_blobs {
            di.extend_from_slice(b);
        }
        secs.push(wrap_pri_section(b"[mrm_dataitem]  ", &di));

        // Optional schema reference blob (used by split PRIs referencing a main PRI schema).
        let mut schema_ref_bytes = Vec::new();
        if let Some((ref_checksum, ref_uniq)) = opts.schema_ref {
            let uniq_u16: Vec<u16> = format!("{ref_uniq}\0").encode_utf16().collect();
            schema_ref_bytes.extend_from_slice(&[0u8; 8]);
            schema_ref_bytes.extend_from_slice(&ref_checksum.to_le_bytes());
            schema_ref_bytes.extend_from_slice(&[0u8; 8]);
            schema_ref_bytes.extend_from_slice(&(uniq_u16.len() as u32).to_le_bytes());
            schema_ref_bytes.extend_from_slice(&[0u8; 8]);
            for u in &uniq_u16 {
                schema_ref_bytes.extend_from_slice(&u.to_le_bytes());
            }
            while schema_ref_bytes.len() % 4 != 0 {
                schema_ref_bytes.push(0);
            }
        }

        // [mrm_res_map2_]
        let mut rm = Vec::new();
        let lt_len: u32 = if opts.use_large_table { 12 + 8 + 8 + 8 } else { 0 };
        rm.extend_from_slice(&0u16.to_le_bytes()); // env_sz
        rm.extend_from_slice(&0u16.to_le_bytes()); // num_env
        rm.extend_from_slice(&(if opts.include_schema { schema_sec_idx } else { 0xFFFF }).to_le_bytes());
        rm.extend_from_slice(&(schema_ref_bytes.len() as u16).to_le_bytes());
        rm.extend_from_slice(&0u16.to_le_bytes()); // decn_sec
        rm.extend_from_slice(&2u16.to_le_bytes()); // val_type_count (0=UTF16, 4=UTF8)
        rm.extend_from_slice(&(if opts.use_large_table { 0u16 } else { 1u16 }).to_le_bytes());
        rm.extend_from_slice(&(if opts.use_large_table { 0u16 } else { 1u16 }).to_le_bytes());
        rm.extend_from_slice(&(if opts.use_large_table { 0u32 } else { 1u32 }).to_le_bytes());
        rm.extend_from_slice(&(data_blobs.len() as u32).to_le_bytes());
        rm.extend_from_slice(&0u32.to_le_bytes()); // data_sz
        rm.extend_from_slice(&lt_len.to_le_bytes());
        rm.extend_from_slice(&schema_ref_bytes);
        // Value type table (2 * 8 bytes): idx 0 -> 0 (UTF16), idx 1 -> 4 (UTF8)
        rm.extend_from_slice(&4u32.to_le_bytes());
        rm.extend_from_slice(&0u32.to_le_bytes());
        rm.extend_from_slice(&4u32.to_le_bytes());
        rm.extend_from_slice(&4u32.to_le_bytes());
        if !opts.use_large_table {
            rm.extend_from_slice(&opts.item_idx.to_le_bytes());
            rm.extend_from_slice(&0u16.to_le_bytes());
            rm.extend_from_slice(&1u16.to_le_bytes());
            rm.extend_from_slice(&0u16.to_le_bytes());
            rm.extend_from_slice(&opts.decision_idx.to_le_bytes());
            rm.extend_from_slice(&0u16.to_le_bytes());
        }
        for (idx, &vt_idx) in cand_vt.iter().enumerate() {
            rm.push(1); // type = DataItem
            rm.push(vt_idx);
            rm.extend_from_slice(&opts.source_file_idx.to_le_bytes());
            rm.extend_from_slice(&(idx as u16).to_le_bytes());
            rm.extend_from_slice(&data_sec_idx.to_le_bytes());
        }
        if opts.use_large_table {
            for v in [
                1u32,
                1,
                1,
                u32::from(opts.item_idx),
                0,
                1,
                0,
                u32::from(opts.decision_idx),
                0,
            ] {
                rm.extend_from_slice(&v.to_le_bytes());
            }
        }
        secs.push(wrap_pri_section(b"[mrm_res_map2_]\0", &rm));

        let toc_off = 32u32;
        let data_off = toc_off + (secs.len() as u32) * 32;
        let mut total_data = 0u32;
        let mut toc = Vec::new();
        for s in &secs {
            toc.extend_from_slice(&s[..16]);
            toc.extend_from_slice(&0u64.to_le_bytes());
            toc.extend_from_slice(&total_data.to_le_bytes());
            toc.extend_from_slice(&(s.len() as u32).to_le_bytes());
            total_data += s.len() as u32;
        }
        let total_size = data_off + total_data;
        let mut file = Vec::with_capacity(total_size as usize);
        file.extend_from_slice(b"mrm_pri2");
        file.extend_from_slice(&0u32.to_le_bytes());
        file.extend_from_slice(&total_size.to_le_bytes());
        file.extend_from_slice(&toc_off.to_le_bytes());
        file.extend_from_slice(&data_off.to_le_bytes());
        file.extend_from_slice(&(secs.len() as u16).to_le_bytes());
        file.extend_from_slice(&0u16.to_le_bytes());
        file.extend_from_slice(&0u32.to_le_bytes());
        file.extend_from_slice(&toc);
        for s in &secs {
            file.extend_from_slice(s);
        }
        file
    }

    #[test]
    fn pri_extractor_reads_main_split_and_large_table_and_survives_corrupt_bytes() {
        let main_pri = build_synthetic_pri_ex(SyntheticPriOpts {
            value_utf16: Some("Calculator"),
            ..SyntheticPriOpts::default()
        });
        let split_zh = build_synthetic_pri_ex(SyntheticPriOpts {
            include_schema: false,
            schema_ref: Some((0x1234_5678, "ms-appx://test/")),
            value_utf16: Some("计算器"),
            value_utf8: Some("Windows 计算器"),
            ..SyntheticPriOpts::default()
        });
        let got = extract_pri_strings_for_keys(&main_pri, &[split_zh.as_slice()], &["Resources/AppName"]);
        assert_eq!(got, vec!["Calculator", "计算器", "Windows 计算器"]);

        // Large-table variant (>65k candidates layout) also resolves cleanly.
        let main_large = build_synthetic_pri_ex(SyntheticPriOpts {
            value_utf16: Some("Photos"),
            value_utf8: Some("照片"),
            use_large_table: true,
            ..SyntheticPriOpts::default()
        });
        let got_large = extract_pri_strings_for_keys(&main_large, &[], &["resources/appname"]);
        assert_eq!(got_large, vec!["Photos", "照片"]);

        // Corrupt/truncated/empty bytes must never panic and must return empty safely.
        assert!(extract_pri_strings_for_keys(b"", &[], &["Resources/AppName"]).is_empty());
        assert!(extract_pri_strings_for_keys(b"not a pri file", &[], &["Resources/AppName"]).is_empty());
        let mut truncated = main_pri.clone();
        truncated.truncate(48);
        assert!(extract_pri_strings_for_keys(&truncated, &[&truncated], &["Resources/AppName"]).is_empty());
    }

    #[test]
    fn pri_extractor_handles_multi_schema_binding_hschema_v1_multiversion_and_safety_bounds() {
        // P1-1: Multi-schema main PRI (`Microsoft.UI.Xaml` first, app schema second):
        // - App's own res_map binds to app schema (item_idx=5), NOT Xaml's item_idx=99.
        // - Split PRI referencing app schema (matching checksum+uniqueName) extracts cleanly.
        // - Split PRI referencing a mismatched schema MUST NOT cross-contaminate strings.
        // - Standalone split PRI with its own local schema uses its own item index (item_idx=12).
        let multi_main = build_synthetic_pri_ex(SyntheticPriOpts {
            include_extra_xaml_schema: true,
            item_idx: 5,
            value_utf16: Some("MultiSchemaApp"),
            ..SyntheticPriOpts::default()
        });
        let matching_split = build_synthetic_pri_ex(SyntheticPriOpts {
            include_schema: false,
            item_idx: 5,
            schema_ref: Some((0x1234_5678, "ms-appx://test/")),
            value_utf16: Some("多架构应用"),
            ..SyntheticPriOpts::default()
        });
        let mismatched_split = build_synthetic_pri_ex(SyntheticPriOpts {
            include_schema: false,
            item_idx: 5,
            schema_ref: Some((0xDEAD_BEEF, "ms-appx://OtherPkg/")),
            value_utf16: Some("WrongPackageName"),
            ..SyntheticPriOpts::default()
        });
        let standalone_split = build_synthetic_pri_ex(SyntheticPriOpts {
            include_schema: true,
            item_idx: 12,
            value_utf16: Some("独立语言包应用"),
            ..SyntheticPriOpts::default()
        });
        let got_multi = extract_pri_strings_for_keys(
            &multi_main,
            &[
                matching_split.as_slice(),
                mismatched_split.as_slice(),
                standalone_split.as_slice(),
            ],
            &["Resources/AppName"],
        );
        assert_eq!(got_multi, vec!["MultiSchemaApp", "多架构应用", "独立语言包应用"]);

        // P1-3: Non-extended `[mrm_hschema]` AND `num_versions = 2` `[mrm_hschemaex]` both parse cleanly.
        let hschema_v1 = build_synthetic_pri_ex(SyntheticPriOpts {
            schema_extended: false,
            value_utf16: Some("LegacySchemaApp"),
            ..SyntheticPriOpts::default()
        });
        assert_eq!(
            extract_pri_strings_for_keys(&hschema_v1, &[], &["Resources/AppName"]),
            vec!["LegacySchemaApp"]
        );
        let hschema_v2_versions = build_synthetic_pri_ex(SyntheticPriOpts {
            schema_extended: true,
            schema_num_versions: 2,
            value_utf16: Some("MultiVersionSchemaApp"),
            ..SyntheticPriOpts::default()
        });
        assert_eq!(
            extract_pri_strings_for_keys(&hschema_v2_versions, &[], &["Resources/AppName"]),
            vec!["MultiVersionSchemaApp"]
        );

        // P2-4: External `sourceFileIndex != 0` and out-of-range `decision_idx` fail closed.
        let external_source = build_synthetic_pri_ex(SyntheticPriOpts {
            source_file_idx: 1,
            value_utf16: Some("ExternalOnly"),
            ..SyntheticPriOpts::default()
        });
        assert!(extract_pri_strings_for_keys(&external_source, &[], &["Resources/AppName"]).is_empty());
        let bad_decision = build_synthetic_pri_ex(SyntheticPriOpts {
            decision_idx: 99,
            value_utf16: Some("BadDecision"),
            ..SyntheticPriOpts::default()
        });
        assert!(extract_pri_strings_for_keys(&bad_decision, &[], &["Resources/AppName"]).is_empty());

        // P1-2: Crafted PRI with overlapping TOC sections MUST be rejected cleanly.
        let mut overlapping = multi_main.clone();
        // Force TOC entry 1's offset (at toc_off + 32 + 24) to equal TOC entry 0's offset (0).
        overlapping[32 + 32 + 24..32 + 32 + 28].copy_from_slice(&0u32.to_le_bytes());
        assert!(extract_pri_strings_for_keys(&overlapping, &[], &["Resources/AppName"]).is_empty());
    }
}
