//! Live Windows application catalog discovery with short in-process caching:
//! 1. `shell:AppsFolder` (localized display name + AUMID + verified `.exe` path + multi-locale PE metadata)
//! 2. Registry `SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths` (`HKCU` + `HKLM`)
//! 3. `.exe` multi-locale version metadata (`ProductName` / `FileDescription`) via `GetFileVersionInfoW`
//! 4. System default browser (`http\UserChoice`), registered browsers (`StartMenuInternet`), and `mailto` handler

use std::collections::HashMap;
use std::ffi::c_void;
use std::path::Path;
use std::sync::{Mutex, OnceLock};
use std::time::Duration;

use windows::Win32::Foundation::{
    ERROR_INSUFFICIENT_BUFFER, ERROR_MORE_DATA, ERROR_NO_MORE_ITEMS, ERROR_SUCCESS, PROPERTYKEY,
};
use windows::Win32::Storage::FileSystem::{
    GetFileVersionInfoSizeW, GetFileVersionInfoW, GetLongPathNameW, VerQueryValueW,
};
use windows::Win32::Storage::Packaging::Appx::{
    FindPackagesByPackageFamily, GetPackagePathByFullName, PACKAGE_FILTER_HEAD, PACKAGE_FILTER_RESOURCE,
};
use windows::Win32::System::Com::CoTaskMemFree;
use windows::Win32::System::Registry::{
    HKEY, HKEY_CLASSES_ROOT, HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE, KEY_READ, RRF_RT_REG_SZ, RegCloseKey,
    RegEnumKeyExW, RegGetValueW, RegOpenKeyExW,
};
use windows::Win32::UI::Shell::{
    BHID_EnumItems, IEnumShellItems, IShellItem, IShellItem2, SHCreateItemFromParsingName, SHLoadIndirectString,
    SIGDN_NORMALDISPLAY,
};
use windows::core::{GUID, HSTRING, Interface, PCWSTR, PWSTR, w};

use crate::catalog::{self, CatalogEntry, CatalogSource, DefaultBrowser, TimedSingleFlightCache, VersionNames};

const APP_ID: PROPERTYKEY = PROPERTYKEY {
    fmtid: GUID::from_u128(0x9f4c2855_9f79_4b39_a8d0_e1d42de1d5f3),
    pid: 5,
};
const TARGET: PROPERTYKEY = PROPERTYKEY {
    fmtid: GUID::from_u128(0xb9b4b3fc_2b51_4a42_b5d8_324146afcf25),
    pid: 2,
};
const ARGUMENTS: PROPERTYKEY = PROPERTYKEY {
    fmtid: GUID::from_u128(0x436f2667_14e2_4feb_b30a_146c53b5b674),
    pid: 100,
};

const CACHE_TTL: Duration = Duration::from_secs(60);

fn apps_folder_cache() -> &'static TimedSingleFlightCache<Vec<CatalogEntry>> {
    static CACHE: OnceLock<TimedSingleFlightCache<Vec<CatalogEntry>>> = OnceLock::new();
    CACHE.get_or_init(|| TimedSingleFlightCache::new(CACHE_TTL))
}

fn default_browser_cache() -> &'static TimedSingleFlightCache<Option<DefaultBrowser>> {
    static CACHE: OnceLock<TimedSingleFlightCache<Option<DefaultBrowser>>> = OnceLock::new();
    CACHE.get_or_init(|| TimedSingleFlightCache::new(CACHE_TTL))
}

fn registered_browsers_cache() -> &'static TimedSingleFlightCache<Vec<String>> {
    static CACHE: OnceLock<TimedSingleFlightCache<Vec<String>>> = OnceLock::new();
    CACHE.get_or_init(|| TimedSingleFlightCache::new(CACHE_TTL))
}

struct RegKeyGuard(HKEY);

impl Drop for RegKeyGuard {
    fn drop(&mut self) {
        // SAFETY: `self.0` was opened by RegOpenKeyExW and is owned exclusively by this guard.
        unsafe {
            let _ = RegCloseKey(self.0);
        }
    }
}

/// True only when `path` is an existing regular file and NOT a reparse point / symlink.
pub(super) fn is_plain_local_file(path: &str) -> bool {
    use std::os::windows::fs::MetadataExt;
    let p = Path::new(path);
    p.symlink_metadata()
        .is_ok_and(|m| m.is_file() && (m.file_attributes() & 0x400) == 0)
}

/// Canonicalize a verified local `.exe` path via Win32 `GetLongPathNameW` so 8.3 short paths
/// (e.g. `C:\PROGRA~1\...`) deduplicate cleanly against full paths across `AppsFolder` and `App Paths`.
fn canonicalize_long_path(path: &str) -> String {
    let short = HSTRING::from(path);
    // SAFETY: read-only length query for `GetLongPathNameW`.
    let needed = unsafe { GetLongPathNameW(&short, None) };
    if !(1..=32_768).contains(&needed) {
        return path.to_string();
    }
    let mut buf = vec![0u16; needed as usize + 1];
    // SAFETY: writable UTF-16 slice sized to `needed + 1`.
    let len = unsafe { GetLongPathNameW(&short, Some(&mut buf)) };
    if len == 0 || (len as usize) >= buf.len() {
        return path.to_string();
    }
    let long = String::from_utf16_lossy(&buf[..len as usize]).trim().to_string();
    if catalog::is_local_exe(&long) {
        long
    } else {
        path.to_string()
    }
}

fn enum_subkeys(root: HKEY, subkey: &str) -> Vec<String> {
    let sub = HSTRING::from(subkey);
    let mut hkey = HKEY::default();
    // SAFETY: read-only registry key open.
    let status = unsafe { RegOpenKeyExW(root, &sub, Some(0), KEY_READ, &mut hkey) };
    if status != ERROR_SUCCESS {
        return Vec::new();
    }
    let _guard = RegKeyGuard(hkey);
    let mut names = Vec::new();
    let mut index = 0u32;
    let mut buf = [0u16; 260];
    loop {
        let mut len = buf.len() as u32;
        // SAFETY: `buf` holds `len` UTF-16 code units; `hkey` stays open for the lifetime of `_guard`.
        let err = unsafe {
            RegEnumKeyExW(
                hkey,
                index,
                Some(PWSTR(buf.as_mut_ptr())),
                &mut len,
                None,
                None,
                None,
                None,
            )
        };
        if err == ERROR_NO_MORE_ITEMS {
            break;
        }
        if err == ERROR_MORE_DATA {
            index = index.saturating_add(1);
            continue;
        }
        if err != ERROR_SUCCESS {
            break;
        }
        let end = (len as usize).min(buf.len());
        let name = String::from_utf16_lossy(&buf[..end]).trim().to_string();
        if !name.is_empty() {
            names.push(name);
        }
        index = index.saturating_add(1);
    }
    names
}

// Keep benign Start Menu shortcut telemetry allow-list identical to launch.rs.
pub(super) fn benign_shortcut_args(args: &str) -> bool {
    let trimmed = args.trim();
    if trimmed.is_empty() {
        return true;
    }
    trimmed.split_whitespace().all(|token| {
        matches!(
            token.to_ascii_lowercase().as_str(),
            "--source-shortcut-location=start-menu"
                | "--source-shortcut-location=desktop"
                | "--source-shortcut-location=taskbar"
                | "--launch-from=startmenu"
                | "--launch-from=start-menu"
                | "--launch-from=desktop"
                | "--launch-from=taskbar"
                | "/from=startmenu"
                | "/from=desktop"
                | "/from=taskbar"
        )
    })
}

unsafe fn shell_text(value: windows::core::Result<PWSTR>) -> Option<String> {
    let ptr = value.ok()?;
    if ptr.is_null() {
        return None;
    }
    // SAFETY: IShellItem strings are NUL-terminated and caller-owned.
    let text = unsafe { ptr.to_string() }.ok();
    unsafe { CoTaskMemFree(Some(ptr.0.cast())) };
    text
}

#[derive(Debug, Clone, Default)]
struct MsixMetadata {
    localized_display_names: Vec<String>,
    alias_stems: Vec<String>,
    exe_path: Option<String>,
}

const MAX_MANIFEST_FILE_BYTES: u64 = 1024 * 1024;
const MAX_PRI_FILE_BYTES: u64 = 16 * 1024 * 1024;
const MAX_SPLIT_PRIS: usize = 16;

fn is_plain_dir(path: &Path) -> bool {
    use std::os::windows::fs::MetadataExt;
    path.symlink_metadata()
        .is_ok_and(|m| m.is_dir() && (m.file_attributes() & 0x400) == 0)
}

fn read_plain_bounded(path: &str, max_bytes: u64) -> Option<Vec<u8>> {
    use std::io::Read;
    use std::os::windows::fs::MetadataExt;
    if !is_plain_local_file(path) {
        return None;
    }
    let file = std::fs::File::open(path).ok()?;
    let meta = file.metadata().ok()?;
    if !meta.is_file() || (meta.file_attributes() & 0x400) != 0 || meta.len() == 0 || meta.len() > max_bytes {
        return None;
    }
    let mut buf = Vec::with_capacity((meta.len() as usize).min(max_bytes as usize));
    file.take(max_bytes.saturating_add(1)).read_to_end(&mut buf).ok()?;
    (!buf.is_empty() && (buf.len() as u64) <= max_bytes).then_some(buf)
}

fn resolve_contained_package_exe(install_dir: &str, rel_exe: &str) -> Option<String> {
    let trimmed = rel_exe.trim();
    if trimmed.is_empty()
        || trimmed.starts_with(['\\', '/'])
        || trimmed.contains(':')
        || trimmed.chars().any(char::is_control)
    {
        return None;
    }
    let parts: Vec<&str> = trimmed.split(['\\', '/']).collect();
    if parts.is_empty() || parts.iter().any(|p| p.is_empty() || *p == "." || *p == "..") {
        return None;
    }
    let mut cur = std::path::PathBuf::from(install_dir);
    if !is_plain_dir(&cur) {
        return None;
    }
    for dir_seg in &parts[..parts.len() - 1] {
        cur.push(dir_seg);
        if !is_plain_dir(&cur) {
            return None;
        }
    }
    cur.push(parts[parts.len() - 1]);
    let candidate = cur.to_string_lossy().into_owned();
    (catalog::is_local_exe(&candidate) && is_plain_local_file(&candidate)).then(|| canonicalize_long_path(&candidate))
}

fn is_language_pri_filename(name_low: &str) -> bool {
    let Some(mid) = name_low.strip_prefix("resources.").and_then(|s| s.strip_suffix(".pri")) else {
        return false;
    };
    if mid.is_empty() {
        return false;
    }
    !mid.split('_').any(|tok| {
        tok.starts_with("scale-")
            || tok.starts_with("contrast-")
            || tok.starts_with("dxfeaturelevel-")
            || tok.starts_with("homeregion-")
            || tok.starts_with("targetsize-")
            || tok.starts_with("layoutdir-")
            || tok.starts_with("altform-")
            || tok.starts_with("theme-")
            || tok.starts_with("configuration-")
    })
}

fn find_family_packages(family: &str, filter: u32) -> Vec<String> {
    let fam = HSTRING::from(family);
    let mut count = 0u32;
    let mut buf_len = 0u32;
    // SAFETY: two-step Win32 length probe for `FindPackagesByPackageFamily`.
    let status = unsafe { FindPackagesByPackageFamily(&fam, filter, &mut count, None, &mut buf_len, None, None) };
    if (status != ERROR_INSUFFICIENT_BUFFER && status != ERROR_SUCCESS)
        || count == 0
        || buf_len == 0
        || count > 256
        || buf_len > 65_536
    {
        return Vec::new();
    }
    let mut ptrs = vec![PWSTR::null(); count as usize];
    let mut buf = vec![0u16; buf_len as usize];
    // SAFETY: `ptrs` and `buf` are allocated to the exact lengths reported above.
    let status = unsafe {
        FindPackagesByPackageFamily(
            &fam,
            filter,
            &mut count,
            Some(ptrs.as_mut_ptr()),
            &mut buf_len,
            Some(PWSTR(buf.as_mut_ptr())),
            None,
        )
    };
    if status != ERROR_SUCCESS {
        return Vec::new();
    }
    let mut out = Vec::new();
    for ptr in ptrs.into_iter().take(count as usize) {
        if !ptr.is_null()
            && let Ok(name) = unsafe { ptr.to_string() }
        {
            let trimmed = name.trim().to_string();
            if !trimmed.is_empty() {
                out.push(trimmed);
            }
        }
    }
    out
}

fn package_install_path(full_name: &str) -> Option<String> {
    let full = HSTRING::from(full_name);
    let mut path_len = 0u32;
    // SAFETY: read-only buffer-length query for `GetPackagePathByFullName`.
    let status = unsafe { GetPackagePathByFullName(&full, &mut path_len, None) };
    if (status != ERROR_INSUFFICIENT_BUFFER && status != ERROR_SUCCESS) || !(4..=32_768).contains(&path_len) {
        return None;
    }
    let mut buf = vec![0u16; path_len as usize];
    // SAFETY: `buf` has `path_len` writable UTF-16 code units.
    let status = unsafe { GetPackagePathByFullName(&full, &mut path_len, Some(PWSTR(buf.as_mut_ptr()))) };
    if status != ERROR_SUCCESS {
        return None;
    }
    let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
    let text = String::from_utf16_lossy(&buf[..end]).trim().to_string();
    (!text.is_empty()).then_some(text)
}

fn load_indirect_string(uri: &str) -> Option<String> {
    let src = HSTRING::from(uri);
    let mut buf = [0u16; 512];
    // SAFETY: `buf` is a valid writable UTF-16 buffer for `SHLoadIndirectString`.
    let ok = unsafe { SHLoadIndirectString(&src, &mut buf, None) }.is_ok();
    if !ok {
        return None;
    }
    let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
    let text = String::from_utf16_lossy(&buf[..end]).trim().to_string();
    (!text.is_empty() && !text.chars().any(char::is_control)).then_some(text)
}

fn push_unique_exact(dst: &mut Vec<String>, val: String) {
    let trimmed = val.trim();
    if trimmed.is_empty() {
        return;
    }
    let norm = catalog::normalize_exact(trimmed);
    if !dst.iter().any(|existing| catalog::normalize_exact(existing) == norm) {
        dst.push(trimmed.to_string());
    }
}

fn read_msix_metadata_cached(aumid: &str) -> MsixMetadata {
    static CACHE: OnceLock<Mutex<HashMap<String, (std::time::Instant, MsixMetadata)>>> = OnceLock::new();
    let Some((family, app_id)) = aumid.trim().split_once('!') else {
        return MsixMetadata::default();
    };
    if family.is_empty() || app_id.is_empty() {
        return MsixMetadata::default();
    }
    let main_pkgs = find_family_packages(family, PACKAGE_FILTER_HEAD);
    let Some(main_full) = main_pkgs.first() else {
        return MsixMetadata::default();
    };
    let mut lang_splits: Vec<String> = find_family_packages(family, PACKAGE_FILTER_RESOURCE)
        .into_iter()
        .filter(|p| p.to_ascii_lowercase().contains("language-"))
        .collect();
    lang_splits.sort();
    lang_splits.truncate(MAX_SPLIT_PRIS);

    let Some(install_dir) = package_install_path(main_full) else {
        return MsixMetadata::default();
    };

    // Collect sorted inbox language PRIs in `<install_dir>\pris\resources.<lang>.pri`
    // (skipping scale/contrast/dxfeaturelevel PRIs so `zh-CN` is never starved).
    let mut inbox_pri_names: Vec<(String, String)> = Vec::new();
    let pris_dir = Path::new(&install_dir).join("pris");
    if is_plain_dir(&pris_dir)
        && let Ok(read_dir) = std::fs::read_dir(&pris_dir)
    {
        for entry in read_dir.flatten() {
            let name_low = entry.file_name().to_string_lossy().to_ascii_lowercase();
            if is_language_pri_filename(&name_low) {
                inbox_pri_names.push((name_low, entry.path().to_string_lossy().into_owned()));
            }
        }
        inbox_pri_names.sort_by(|a, b| a.0.cmp(&b.0));
        inbox_pri_names.truncate(MAX_SPLIT_PRIS);
    }

    let inbox_key: Vec<&str> = inbox_pri_names.iter().map(|(n, _)| n.as_str()).collect();
    let cache_key = format!(
        "{}|{}|{}|{}",
        main_full.to_ascii_lowercase(),
        app_id.to_ascii_lowercase(),
        lang_splits.join(";").to_ascii_lowercase(),
        inbox_key.join(";"),
    );
    let lock = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Ok(guard) = lock.lock()
        && let Some((at, cached)) = guard.get(&cache_key)
        && at.elapsed() < CACHE_TTL
    {
        return cached.clone();
    }

    let manifest_path = format!(r"{install_dir}\AppxManifest.xml");
    let Some(xml_bytes) = read_plain_bounded(&manifest_path, MAX_MANIFEST_FILE_BYTES) else {
        return MsixMetadata::default();
    };
    let Ok(xml) = std::str::from_utf8(&xml_bytes) else {
        return MsixMetadata::default();
    };

    let mut out = MsixMetadata::default();
    let info = catalog::parse_appx_manifest(xml, app_id);
    out.alias_stems = info.execution_aliases;

    if let Some(rel_exe) = info.executable.as_deref() {
        out.exe_path = resolve_contained_package_exe(&install_dir, rel_exe);
    }

    let mut pri_keys: Vec<String> = Vec::new();
    let mut raw_refs: Vec<String> = Vec::new();
    for raw in [
        info.visual_display_name,
        info.visual_short_name,
        info.properties_display_name,
    ]
    .into_iter()
    .flatten()
    {
        if let Some(key) = catalog::ms_resource_key(&raw) {
            if !pri_keys.iter().any(|k| k.eq_ignore_ascii_case(&key)) {
                pri_keys.push(key);
                raw_refs.push(raw);
            }
        } else {
            push_unique_exact(&mut out.localized_display_names, raw);
        }
    }

    if !pri_keys.is_empty() {
        let main_pri_path = format!(r"{install_dir}\resources.pri");
        if let Some(main_pri) = read_plain_bounded(&main_pri_path, MAX_PRI_FILE_BYTES) {
            let mut split_bufs: Vec<Vec<u8>> = Vec::new();
            for split_full in &lang_splits {
                if split_bufs.len() >= MAX_SPLIT_PRIS {
                    break;
                }
                if let Some(split_dir) = package_install_path(split_full)
                    && let Some(bytes) = read_plain_bounded(&format!(r"{split_dir}\resources.pri"), MAX_PRI_FILE_BYTES)
                {
                    split_bufs.push(bytes);
                }
            }
            for (_, p) in &inbox_pri_names {
                if split_bufs.len() >= MAX_SPLIT_PRIS * 2 {
                    break;
                }
                if let Some(bytes) = read_plain_bounded(p, MAX_PRI_FILE_BYTES) {
                    split_bufs.push(bytes);
                }
            }
            let split_slices: Vec<&[u8]> = split_bufs.iter().map(Vec::as_slice).collect();
            let key_refs: Vec<&str> = pri_keys.iter().map(String::as_str).collect();
            for val in catalog::extract_pri_strings_for_package(
                &main_pri,
                &split_slices,
                info.package_name.as_deref(),
                &key_refs,
            ) {
                push_unique_exact(&mut out.localized_display_names, val);
            }
        }
        // Defense-in-depth fallback via SHLoadIndirectString when PRI lookup yields empty.
        if out.localized_display_names.is_empty()
            && let Some(pkg_name) = info.package_name.as_deref()
        {
            for raw in &raw_refs {
                if let Some(uri) = catalog::canonical_ms_resource_uri(main_full, pkg_name, raw)
                    && let Some(resolved) = load_indirect_string(&uri)
                {
                    push_unique_exact(&mut out.localized_display_names, resolved);
                }
            }
        }
    }

    if let Ok(mut guard) = lock.lock() {
        if guard.len() >= MAX_VERSION_CACHE_ENTRIES {
            guard.clear();
        }
        guard.insert(cache_key, (std::time::Instant::now(), out.clone()));
    }
    out
}

/// Scan `shell:AppsFolder` once and return all verified desktop & packaged entries.
pub(super) fn scan_apps_folder() -> Vec<CatalogEntry> {
    let mut entries = Vec::new();
    // SAFETY: COM is initialized by win::init; reads only the system AppsFolder.
    unsafe {
        let Ok(root) = SHCreateItemFromParsingName::<_, _, IShellItem>(w!("shell:AppsFolder"), None) else {
            return entries;
        };
        let Ok(items) = root.BindToHandler::<_, IEnumShellItems>(None, &BHID_EnumItems) else {
            return entries;
        };
        loop {
            let mut slot = [None];
            if items.Next(&mut slot, None).is_err() {
                break;
            }
            let Some(item) = slot[0].take() else { break };
            let Some(label) = shell_text(item.GetDisplayName(SIGDN_NORMALDISPLAY)) else {
                continue;
            };
            let label = label.trim().to_string();
            if label.is_empty() {
                continue;
            }
            let Ok(info) = item.cast::<IShellItem2>() else {
                continue;
            };
            let id = shell_text(info.GetString(&APP_ID)).unwrap_or_default();
            if id.contains('!') && id.chars().all(|c| c.is_ascii_alphanumeric() || ".!_-".contains(c)) {
                let msix = read_msix_metadata_cached(&id);
                let target = shell_text(info.GetString(&TARGET))
                    .filter(|p| catalog::is_local_exe(p))
                    .map(|p| {
                        if is_plain_local_file(&p) {
                            canonicalize_long_path(&p)
                        } else {
                            p
                        }
                    })
                    .or(msix.exe_path);
                let stem = target.as_deref().and_then(catalog::exe_stem);
                let (product_names, file_descriptions) =
                    target.as_deref().map(all_version_names_cached).unwrap_or_default();
                entries.push(CatalogEntry {
                    display_name: label,
                    localized_display_names: msix.localized_display_names,
                    exe_path: target,
                    exe_stem: stem,
                    alias_stems: msix.alias_stems,
                    aumid: Some(id),
                    product_names,
                    file_descriptions,
                    source: CatalogSource::AppsFolder,
                });
            } else if let Some(raw_path) = shell_text(info.GetString(&TARGET))
                && catalog::is_local_exe(&raw_path)
                && shell_text(info.GetString(&ARGUMENTS)).is_none_or(|a| benign_shortcut_args(&a))
            {
                let path = if is_plain_local_file(&raw_path) {
                    canonicalize_long_path(&raw_path)
                } else {
                    raw_path
                };
                let stem = catalog::exe_stem(&path);
                let (product_names, file_descriptions) = all_version_names_cached(&path);
                entries.push(CatalogEntry {
                    display_name: label,
                    localized_display_names: Vec::new(),
                    exe_path: Some(path),
                    exe_stem: stem,
                    alias_stems: Vec::new(),
                    aumid: None,
                    product_names,
                    file_descriptions,
                    source: CatalogSource::AppsFolder,
                });
            }
        }
    }
    entries
}

/// Scan `HKCU` and `HKLM` `SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths` for
/// registered local `.exe` applications (validating `is_local_exe` and real non-reparse file).
pub(super) fn scan_app_paths() -> Vec<CatalogEntry> {
    const APP_PATHS_KEY: &str = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths";
    let mut entries = Vec::new();
    for root in [HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE] {
        for subkey_name in enum_subkeys(root, APP_PATHS_KEY) {
            if !subkey_name.to_ascii_lowercase().ends_with(".exe") {
                continue;
            }
            let full_subkey = format!(r"{APP_PATHS_KEY}\{subkey_name}");
            let Some(raw) = reg_string(root, &full_subkey, None) else {
                continue;
            };
            let trimmed = raw.trim().trim_matches('"').trim();
            let raw_path = if catalog::is_local_exe(trimmed) {
                trimmed.to_string()
            } else if let Some(parsed) = catalog::parse_command_exe(&raw) {
                parsed
            } else {
                continue;
            };
            if !catalog::is_local_exe(&raw_path) || !is_plain_local_file(&raw_path) {
                continue;
            }
            let path = canonicalize_long_path(&raw_path);
            let stem = catalog::exe_stem(&path);
            let mut alias_stems = Vec::new();
            if let Some(sub_stem) = catalog::exe_stem(&subkey_name)
                && stem.as_deref().is_none_or(|s| !s.eq_ignore_ascii_case(&sub_stem))
            {
                alias_stems.push(sub_stem);
            }
            let (product_names, file_descriptions) = all_version_names_cached(&path);
            let display_name = product_names
                .first()
                .or_else(|| file_descriptions.first())
                .cloned()
                .or_else(|| stem.clone())
                .unwrap_or_else(|| subkey_name.clone());
            entries.push(CatalogEntry {
                display_name,
                localized_display_names: Vec::new(),
                exe_path: Some(path),
                exe_stem: stem,
                alias_stems,
                aumid: None,
                product_names,
                file_descriptions,
                source: CatalogSource::AppPaths,
            });
        }
    }
    entries
}

/// Cached application catalog (`shell:AppsFolder` merged with Registry `App Paths`,
/// 60s TTL, single-flight coalesced).
pub fn apps_folder_cached() -> Vec<CatalogEntry> {
    apps_folder_cache().get_or_load_if(
        || catalog::merge_catalog_entries(scan_apps_folder(), scan_app_paths()),
        |entries| !entries.is_empty(),
    )
}

/// Warm the default browser registry lookup, registered browsers, and merged
/// application catalog on a dedicated background thread so the first `open`
/// command hits warm in-memory state instead of paying cold Shell enumeration latency.
/// Safe to call repeatedly: skips spawning when caches are already fresh or loading,
/// and coalesces with any overlapping foreground lookup.
#[cfg(feature = "client-core")]
pub fn prewarm_async() {
    if apps_folder_cache().is_fresh_or_loading() && default_browser_cache().is_fresh_or_loading() {
        return;
    }
    let _ = std::thread::Builder::new().name("catalog-prewarm".into()).spawn(|| {
        let Ok(_com) = super::initialize_com() else {
            return;
        };
        let _ = default_browser_cached();
        let _ = registered_browser_exes_cached();
        let _ = apps_folder_cached();
    });
}

const MAX_REG_STRING_BYTES: u32 = 65_536;
const MAX_VER_TRANSLATIONS: usize = 32;
const MAX_VERSION_CACHE_ENTRIES: usize = 2048;

fn reg_string(root: HKEY, subkey: &str, value: Option<&str>) -> Option<String> {
    let sub = HSTRING::from(subkey);
    let val = value.map(HSTRING::from);
    let mut bytes = 0u32;
    // SAFETY: read-only registry query to measure required buffer length.
    let status = unsafe {
        RegGetValueW(
            root,
            &sub,
            val.as_ref().map_or(PCWSTR::null(), |v| PCWSTR(v.as_ptr())),
            RRF_RT_REG_SZ,
            None,
            None,
            Some(&mut bytes),
        )
    };
    if status.is_err() || !(2..=MAX_REG_STRING_BYTES).contains(&bytes) {
        return None;
    }
    let mut buf = vec![0u16; (bytes as usize).div_ceil(2)];
    let mut actual = (buf.len() * 2) as u32;
    // SAFETY: writable UTF-16 buffer sized to `actual` bytes.
    let status = unsafe {
        RegGetValueW(
            root,
            &sub,
            val.as_ref().map_or(PCWSTR::null(), |v| PCWSTR(v.as_ptr())),
            RRF_RT_REG_SZ,
            None,
            Some(buf.as_mut_ptr().cast::<c_void>()),
            Some(&mut actual),
        )
    };
    if status.is_err() || actual > (buf.len() * 2) as u32 {
        return None;
    }
    let filled = &buf[..(actual as usize) / 2];
    let end = filled.iter().position(|&c| c == 0).unwrap_or(filled.len());
    let text = String::from_utf16_lossy(&filled[..end]).trim().to_string();
    (!text.is_empty()).then_some(text)
}

/// Read the system default HTTP browser from Windows Registry (`http\UserChoice`),
/// cached 60s with single-flight coalescing.
pub(crate) fn default_browser_cached() -> Option<DefaultBrowser> {
    default_browser_cache().get_or_load(read_default_browser)
}

fn read_default_browser() -> Option<DefaultBrowser> {
    let prog_id = reg_string(
        HKEY_CURRENT_USER,
        r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice",
        Some("ProgId"),
    )?;
    let cmd = reg_string(HKEY_CLASSES_ROOT, &format!(r"{prog_id}\shell\open\command"), None)?;
    let raw_exe = catalog::parse_safe_handler_exe(&cmd)?;
    let exe_path = if is_plain_local_file(&raw_exe) {
        canonicalize_long_path(&raw_exe)
    } else {
        raw_exe
    };
    let exe_stem = catalog::exe_stem(&exe_path)?;
    Some(DefaultBrowser {
        prog_id,
        exe_path,
        exe_stem,
    })
}

fn read_registered_browser_exes() -> Vec<String> {
    const START_MENU_INTERNET: &str = r"SOFTWARE\Clients\StartMenuInternet";
    let mut exes = Vec::new();
    let mut push_unique = |path: String| {
        if catalog::is_local_exe(&path)
            && !catalog::is_denied_handler_exe(&path)
            && !exes.iter().any(|p: &String| catalog::same_app_image(p, &path))
        {
            exes.push(path);
        }
    };
    if let Some(browser) = default_browser_cached() {
        push_unique(browser.exe_path);
    }
    for root in [HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE] {
        for client in enum_subkeys(root, START_MENU_INTERNET) {
            let cmd_key = format!(r"{START_MENU_INTERNET}\{client}\shell\open\command");
            if let Some(cmd) = reg_string(root, &cmd_key, None)
                && let Some(raw_exe) = catalog::parse_safe_handler_exe(&cmd)
            {
                let exe = if is_plain_local_file(&raw_exe) {
                    canonicalize_long_path(&raw_exe)
                } else {
                    raw_exe
                };
                push_unique(exe);
            }
        }
    }
    exes
}

/// Cached list of OS-registered web browser `.exe` paths from `http\UserChoice` and
/// `StartMenuInternet` (live OS metadata only; zero hardcoded third-party brands).
pub(crate) fn registered_browser_exes_cached() -> Vec<String> {
    registered_browsers_cache().get_or_load(read_registered_browser_exes)
}

/// True when `path` matches the system default browser or a registered `StartMenuInternet` browser.
pub(crate) fn is_registered_browser_exe(path: &str) -> bool {
    !catalog::is_denied_handler_exe(path)
        && registered_browser_exes_cached()
            .iter()
            .any(|exe| catalog::same_app_image(exe, path) || catalog::same_app_image(path, exe))
}

/// Resolve the registered local `.exe` mail client and strictly allow-listed compose
/// prefix args for `mailto:` links via Registry `HKCU\...\UrlAssociations\mailto\UserChoice`
/// (failing closed without fallback when `UserChoice` is set to a `DelegateExecute`-only or
/// unsupported handler), falling back to `HKCR\mailto\shell\open\command` only when no
/// `UserChoice` `ProgId` is configured.
pub(crate) fn mailto_handler_command() -> Option<catalog::MailtoCommand> {
    let cmd_subkey = match reg_string(
        HKEY_CURRENT_USER,
        r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\mailto\UserChoice",
        Some("ProgId"),
    ) {
        Some(prog_id) => format!(r"{prog_id}\shell\open\command"),
        None => r"mailto\shell\open\command".to_string(),
    };
    let raw_cmd = reg_string(HKEY_CLASSES_ROOT, &cmd_subkey, None)?;
    let mut parsed = catalog::parse_mailto_command(&raw_cmd)?;
    if !is_plain_local_file(&parsed.exe_path) {
        return None;
    }
    parsed.exe_path = canonicalize_long_path(&parsed.exe_path);
    Some(parsed)
}

fn ver_query_u16_slice(buf: &[u32], ptr: *const c_void, count_u16: usize) -> Option<&[u16]> {
    if ptr.is_null() || count_u16 == 0 || !ptr.cast::<u16>().is_aligned() {
        return None;
    }
    let buf_start = buf.as_ptr() as usize;
    let buf_byte_len = buf.len().checked_mul(std::mem::size_of::<u32>())?;
    let buf_end = buf_start.checked_add(buf_byte_len)?;
    let addr = ptr as usize;
    if !(buf_start..=buf_end).contains(&addr) {
        return None;
    }
    let byte_len = count_u16.checked_mul(std::mem::size_of::<u16>())?;
    let end = addr.checked_add(byte_len)?;
    if end > buf_end {
        return None;
    }
    // SAFETY: `ptr` is non-null, properly aligned for `u16`, and lies strictly inside `buf`.
    Some(unsafe { std::slice::from_raw_parts(ptr.cast::<u16>(), count_u16) })
}

fn query_ver_string(buf: &[u32], subblock: &str) -> Option<String> {
    let block = HSTRING::from(subblock);
    let mut ptr: *mut c_void = std::ptr::null_mut();
    let mut len = 0u32;
    // SAFETY: `buf` holds the version resource populated by GetFileVersionInfoW;
    // `ver_query_u16_slice` validates pointer bounds and alignment before reading.
    let ok = unsafe { VerQueryValueW(buf.as_ptr().cast(), &block, &mut ptr, &mut len) }.as_bool();
    if !ok {
        return None;
    }
    let slice = ver_query_u16_slice(buf, ptr, len as usize)?;
    let end = slice.iter().position(|&c| c == 0).unwrap_or(slice.len());
    let text = String::from_utf16_lossy(&slice[..end]).trim().to_string();
    (!text.is_empty()).then_some(text)
}

fn read_all_version_names(image_path: &str) -> (Vec<String>, Vec<String>) {
    let path = HSTRING::from(image_path);
    let mut handle = 0u32;
    // SAFETY: read-only query of PE version resource size.
    let size = unsafe { GetFileVersionInfoSizeW(&path, Some(&mut handle)) };
    if size == 0 || size > 4 * 1024 * 1024 {
        return (Vec::new(), Vec::new());
    }
    // Allocate as `Vec<u32>` so the version buffer is 4-byte aligned for `u16`/`u32` reads.
    let mut buf = vec![0u32; (size as usize).div_ceil(std::mem::size_of::<u32>())];
    // SAFETY: `buf` has at least `size` writable bytes.
    if unsafe { GetFileVersionInfoW(&path, Some(0), size, buf.as_mut_ptr().cast()) }.is_err() {
        return (Vec::new(), Vec::new());
    }
    let mut langs: Vec<String> = Vec::new();
    let mut ptr: *mut c_void = std::ptr::null_mut();
    let mut len = 0u32;
    // SAFETY: read translation table (pairs of u16 language/codepage IDs); `len` is in bytes.
    if unsafe { VerQueryValueW(buf.as_ptr().cast(), w!(r"\VarFileInfo\Translation"), &mut ptr, &mut len) }.as_bool()
        && len >= 4
        && let Some(words) = ver_query_u16_slice(&buf, ptr, ((len as usize) / 2).min(MAX_VER_TRANSLATIONS * 2))
    {
        for pair in words.chunks_exact(2).take(MAX_VER_TRANSLATIONS) {
            let lang = format!("{:04x}{:04x}", pair[0], pair[1]);
            if !langs.iter().any(|l| l.eq_ignore_ascii_case(&lang)) {
                langs.push(lang);
            }
        }
    }
    for fallback in ["080404b0", "040904b0", "040904e4"] {
        if !langs.iter().any(|l| l.eq_ignore_ascii_case(fallback)) {
            langs.push(fallback.to_string());
        }
    }
    let collect = |field: &str| {
        let mut out: Vec<String> = Vec::new();
        for lang in &langs {
            if let Some(val) = query_ver_string(&buf, &format!(r"\StringFileInfo\{lang}\{field}")) {
                let norm = catalog::normalize_exact(&val);
                if !out.iter().any(|existing| catalog::normalize_exact(existing) == norm) {
                    out.push(val);
                }
            }
        }
        out
    };
    (collect("ProductName"), collect("FileDescription"))
}

type MultiVersionNames = (Vec<String>, Vec<String>);
type MultiVersionCache = OnceLock<Mutex<HashMap<String, MultiVersionNames>>>;

/// Cached multi-locale `.exe` `(product_names, file_descriptions)` across every
/// translation block in `\VarFileInfo\Translation` plus standard fallbacks.
pub fn all_version_names_cached(image_path: &str) -> (Vec<String>, Vec<String>) {
    static CACHE: MultiVersionCache = OnceLock::new();
    let key = image_path.to_ascii_lowercase();
    let lock = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Ok(guard) = lock.lock()
        && let Some(cached) = guard.get(&key)
    {
        return cached.clone();
    }
    let names = read_all_version_names(image_path);
    if (!names.0.is_empty() || !names.1.is_empty())
        && let Ok(mut guard) = lock.lock()
    {
        if guard.len() >= MAX_VERSION_CACHE_ENTRIES {
            guard.clear();
        }
        guard.insert(key, names.clone());
    }
    names
}

/// Cached `.exe` `FileDescription` / `ProductName` lookup per image path.
pub fn version_names_cached(image_path: &str) -> VersionNames {
    let (product_names, file_descriptions) = all_version_names_cached(image_path);
    VersionNames {
        file_description: file_descriptions.into_iter().next(),
        product_name: product_names.into_iter().next(),
    }
}

#[cfg(all(test, feature = "client-core"))]
mod tests {
    use super::*;

    #[test]
    fn reads_real_windows_default_browser_and_explorer_version_metadata() {
        let browser = default_browser_cached();
        assert!(browser.is_some(), "expected Windows http\\UserChoice default browser");
        let b = browser.unwrap();
        assert!(
            catalog::is_local_exe(&b.exe_path),
            "unexpected browser path: {}",
            b.exe_path
        );

        let root = std::env::var("SystemRoot").unwrap_or_else(|_| r"C:\Windows".into());
        let explorer = format!(r"{root}\explorer.exe");
        let ver = version_names_cached(&explorer);
        assert!(
            ver.file_description.is_some(),
            "explorer.exe should expose FileDescription"
        );
    }

    #[test]
    fn apps_folder_cache_accelerates_repeat_scans() {
        use std::time::Instant;

        let _com = super::super::init().unwrap();
        let t0 = Instant::now();
        let first = apps_folder_cached();
        let cold = t0.elapsed();
        assert!(!first.is_empty(), "shell:AppsFolder should not be empty");
        let t1 = Instant::now();
        let second = apps_folder_cached();
        let warm = t1.elapsed();
        assert_eq!(first.len(), second.len());
        assert!(
            warm < Duration::from_millis(20),
            "warm cached lookup should be instant (cold={cold:?}, warm={warm:?})"
        );
    }

    #[test]
    fn async_prewarm_populates_catalog_for_instant_first_lookup() {
        use std::time::Instant;

        prewarm_async();
        // Calling a second time while loading or warm is a safe no-op.
        prewarm_async();
        let deadline = Instant::now() + Duration::from_secs(5);
        while !apps_folder_cache().is_fresh_or_loading() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(5));
        }
        // First foreground lookup coalesces onto the background prewarm and returns entries.
        let entries = apps_folder_cached();
        assert!(!entries.is_empty(), "prewarmed shell:AppsFolder should not be empty");
        // Subsequent lookup is strictly warm in memory.
        let t0 = Instant::now();
        let warm = apps_folder_cached();
        let elapsed = t0.elapsed();
        assert_eq!(entries.len(), warm.len());
        assert!(
            elapsed < Duration::from_millis(20),
            "post-prewarm lookup should be hot (elapsed={elapsed:?})"
        );
    }

    #[test]
    fn msix_apps_resolve_multilingual_names_and_execution_aliases_live() {
        let _com = super::super::init().unwrap();
        let entries = apps_folder_cached();
        let has_settings = entries.iter().any(|e| {
            e.aumid
                .as_deref()
                .is_some_and(|a| a.to_ascii_lowercase().starts_with("windows.immersivecontrolpanel_"))
        });
        if has_settings {
            assert!(
                matches!(
                    catalog::lookup_catalog("Settings", &entries, None),
                    catalog::CatalogLookup::Found(catalog::ResolvedTarget::Packaged(_))
                ),
                "expected Settings to resolve via MSIX PRI multilingual names"
            );
        }
        let calc_entry = entries.iter().find(|e| {
            e.aumid
                .as_deref()
                .is_some_and(|a| a.to_ascii_lowercase().starts_with("microsoft.windowscalculator_"))
        });
        if let Some(calc) = calc_entry {
            assert!(
                matches!(
                    catalog::lookup_catalog("Calculator", &entries, None),
                    catalog::CatalogLookup::Found(catalog::ResolvedTarget::Packaged(_))
                ),
                "expected Calculator to resolve via MSIX catalog"
            );
            // When zh-hans language split package is installed on this host, "计算器" must also resolve!
            let has_zh_split =
                !find_family_packages("Microsoft.WindowsCalculator_8wekyb3d8bbwe", PACKAGE_FILTER_RESOURCE)
                    .into_iter()
                    .filter(|p| p.to_ascii_lowercase().contains("split.language-zh"))
                    .collect::<Vec<_>>()
                    .is_empty();
            if has_zh_split {
                assert!(
                    calc.localized_display_names.iter().any(|n| n == "计算器"),
                    "Calculator should expose zh-CN name from split PRI, got {:?}",
                    calc.localized_display_names
                );
                assert!(
                    matches!(
                        catalog::lookup_catalog("计算器", &entries, None),
                        catalog::CatalogLookup::Found(catalog::ResolvedTarget::Packaged(_))
                    ),
                    "expected 计算器 to resolve via MSIX split language PRI"
                );
            }
        }
        let term_entry = entries.iter().find(|e| {
            e.aumid
                .as_deref()
                .is_some_and(|a| a.to_ascii_lowercase().starts_with("microsoft.windowsterminal_"))
        });
        if let Some(term) = term_entry {
            assert!(
                term.alias_stems.iter().any(|s| s.eq_ignore_ascii_case("wt")),
                "Windows Terminal should expose official execution alias `wt`, got {:?}",
                term.alias_stems
            );
            assert!(
                matches!(
                    catalog::lookup_catalog("wt", &entries, None),
                    catalog::CatalogLookup::Found(catalog::ResolvedTarget::Packaged(_))
                ),
                "expected `wt` execution alias to resolve to Windows Terminal"
            );
        }
    }

    #[test]
    fn language_pri_filter_and_contained_package_exe_validation() {
        // Keep genuine language PRI files while filtering scale/contrast/dxfeature/theme PRIs.
        assert!(is_language_pri_filename("resources.en-us.pri"));
        assert!(is_language_pri_filename("resources.zh-cn.pri"));
        assert!(is_language_pri_filename("resources.zh-hans.pri"));
        assert!(!is_language_pri_filename("resources.pri"));
        assert!(!is_language_pri_filename("resources.scale-100.pri"));
        assert!(!is_language_pri_filename("resources.contrast-black.pri"));
        assert!(!is_language_pri_filename("resources.dxfeaturelevel-9.pri"));
        assert!(!is_language_pri_filename("resources.theme-dark.pri"));
        assert!(!is_language_pri_filename("resources.zh-cn_scale-125.pri"));

        // Contained package exe accepts double-dot filenames (`foo..bar.exe`) while rejecting
        // traversal (`..\escape.exe`), absolute paths, drive prefixes, and control characters.
        let tmp = std::env::temp_dir().join(format!("stardive-msix-test-{}", std::process::id()));
        let sub = tmp.join("AppSub");
        let _ = std::fs::remove_dir_all(&tmp);
        std::fs::create_dir_all(&sub).expect("create temp package dir");
        let dot_exe = sub.join("foo..bar.exe");
        std::fs::write(&dot_exe, b"MZ").expect("create dummy exe");
        let root_str = tmp.to_string_lossy().into_owned();

        let ok = resolve_contained_package_exe(&root_str, r"AppSub\foo..bar.exe");
        assert!(ok.is_some(), "expected foo..bar.exe to resolve inside package root");
        assert_eq!(resolve_contained_package_exe(&root_str, r"\AppSub\foo..bar.exe"), None);
        assert_eq!(resolve_contained_package_exe(&root_str, r"..\foo..bar.exe"), None);
        assert_eq!(
            resolve_contained_package_exe(&root_str, r"AppSub\..\AppSub\foo..bar.exe"),
            None
        );
        assert_eq!(
            resolve_contained_package_exe(&root_str, r"C:\Windows\notepad.exe"),
            None
        );
        assert_eq!(resolve_contained_package_exe(&root_str, "AppSub\\foo\nbar.exe"), None);

        let _ = std::fs::remove_dir_all(&tmp);
    }
}
