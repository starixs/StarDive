//! Post-install update state tracking and stale installer reclamation (#673 parity).
//!
//! Mirrors macOS `UpdateInstaller` (`update-state.json` + background pruning after a
//! confirmed healthy launch on the upgraded version):
//! - Before launching a verified Windows EXE installer, records `<service_home>\.stardive\updates\update-state.json`
//!   with `from_version` and `to_version`.
//! - On subsequent healthy startup, confirms completed upgrades (`current_version >= to_version`),
//!   removes `update-state.json`, and safely reclaims stale downloaded installer directories
//!   whose semver is `<= current_version` without following symlinks/reparse points.
//! - Preserves any strictly newer staged download (`> current_version`) so a downloaded update
//!   waiting for user confirmation is never discarded.

use std::fs::{self, File};
use std::io::Write;
use std::os::windows::ffi::OsStrExt;
use std::os::windows::fs::MetadataExt;
use std::path::{Path, PathBuf};

use serde_json::{Value, json};
use windows::Win32::Storage::FileSystem::{MOVEFILE_REPLACE_EXISTING, MOVEFILE_WRITE_THROUGH, MoveFileExW};
use windows::core::PCWSTR;

const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
const UPDATE_STATE_FILE: &str = "update-state.json";
const MAX_STATE_BYTES: u64 = 16 * 1024;
const ROLLBACK_DIR_NAME: &str = ".stardive-rollback";
const ROLLBACK_DISCARDED_MARKER: &str = ".discarded";
const MAX_MARKER_BYTES: u64 = 1024;

/// Summary of post-install update cleanup executed on startup.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct UpdateCleanupReport {
    /// `(from_version, to_version)` when this launch confirms a recorded upgrade.
    pub completed_upgrade: Option<(String, String)>,
    /// Stale downloaded installer version folders removed (`<= current_version`).
    pub pruned_versions: Vec<String>,
}

pub fn parse_semver3(version: &str) -> Result<(u32, u32, u32), String> {
    if version != version.trim() {
        return Err("无效的版本号".into());
    }
    let parts: Vec<&str> = version.split('.').collect();
    if parts.len() != 3
        || parts.iter().any(|p| {
            p.is_empty() || p.len() > 6 || !p.bytes().all(|b| b.is_ascii_digit()) || (p.len() > 1 && p.starts_with('0'))
        })
    {
        return Err("无效的版本号".into());
    }
    let major = parts[0].parse::<u32>().map_err(|_| "无效的版本号".to_string())?;
    let minor = parts[1].parse::<u32>().map_err(|_| "无效的版本号".to_string())?;
    let patch = parts[2].parse::<u32>().map_err(|_| "无效的版本号".to_string())?;
    Ok((major, minor, patch))
}

pub fn ensure_upgrade_version(target_version: &str, current_version: &str) -> Result<(u32, u32, u32), String> {
    let target = parse_semver3(target_version)?;
    let current = parse_semver3(current_version)?;
    if target <= current {
        return Err("不允许降级或重复安装旧版本更新".into());
    }
    Ok(target)
}

fn is_symlink_or_reparse(path: &Path) -> bool {
    fs::symlink_metadata(path)
        .is_ok_and(|m| m.file_type().is_symlink() || (m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0)
}

fn updates_dir(service_home: &Path) -> Option<PathBuf> {
    if is_symlink_or_reparse(service_home) {
        return None;
    }
    let stardive = service_home.join(".stardive");
    if is_symlink_or_reparse(&stardive) {
        return None;
    }
    let updates = stardive.join("updates");
    if is_symlink_or_reparse(&updates) {
        return None;
    }
    Some(updates)
}

/// Persist `<service_home>\.stardive\updates\update-state.json` atomically before launching
/// a verified Windows desktop installer.
pub fn record_pending_installer_update(
    service_home: &Path,
    from_version: &str,
    to_version: &str,
) -> Result<PathBuf, String> {
    ensure_upgrade_version(to_version, from_version)?;
    let updates = updates_dir(service_home).ok_or_else(|| "更新目录安全校验未通过".to_string())?;
    fs::create_dir_all(&updates).map_err(|_| "无法创建更新状态目录".to_string())?;
    let target = updates.join(UPDATE_STATE_FILE);
    if is_symlink_or_reparse(&target) {
        return Err("更新状态文件异常".into());
    }
    let payload = json!({
        "schema": 1,
        "from_version": from_version,
        "to_version": to_version,
        "status": "launching",
    });
    let mut raw = serde_json::to_vec_pretty(&payload).map_err(|_| "无法序列化更新状态".to_string())?;
    raw.push(b'\n');

    let nonce = freefall_client_core::owner::random_hex().unwrap_or_else(|_| format!("{}", std::process::id()));
    let tmp = updates.join(format!(
        ".update-state-{}-{}.tmp",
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
        let _ = fs::remove_file(&tmp);
        return Err("无法写入更新状态临时文件".into());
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
        let _ = fs::remove_file(&tmp);
        return Err("无法提交更新状态文件".into());
    }
    Ok(target)
}

fn remove_dir_no_follow(dir: &Path) -> bool {
    if is_symlink_or_reparse(dir) {
        return false;
    }
    let Ok(entries) = fs::read_dir(dir) else {
        return false;
    };
    let mut clean = true;
    for entry in entries.flatten() {
        let path = entry.path();
        if is_symlink_or_reparse(&path) {
            clean = false;
            continue;
        }
        let Ok(meta) = fs::symlink_metadata(&path) else {
            clean = false;
            continue;
        };
        if meta.is_dir() {
            if !remove_dir_no_follow(&path) {
                clean = false;
            }
        } else if fs::remove_file(&path).is_err() {
            clean = false;
        }
    }
    clean && fs::remove_dir(dir).is_ok()
}

/// Confirm any completed upgrade in `update-state.json` and reclaim stale downloaded
/// installer directories (`<= current_version`). Safe to run on every startup.
pub fn reclaim_completed_update_artifacts(service_home: &Path, current_version: &str) -> UpdateCleanupReport {
    let mut report = UpdateCleanupReport::default();
    let Ok(current) = parse_semver3(current_version) else {
        return report;
    };
    let Some(updates) = updates_dir(service_home) else {
        return report;
    };
    if !updates.is_dir() {
        return report;
    }

    let state_path = updates.join(UPDATE_STATE_FILE);
    if let Ok(meta) = fs::symlink_metadata(&state_path)
        && !meta.file_type().is_symlink()
        && (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) == 0
        && meta.is_file()
        && meta.len() <= MAX_STATE_BYTES
        && let Ok(text) = fs::read_to_string(&state_path)
        && let Ok(doc) = serde_json::from_str::<Value>(&text)
    {
        let from_ver = doc["from_version"].as_str().unwrap_or("");
        let to_ver = doc["to_version"].as_str().unwrap_or("");
        if let Ok(target) = parse_semver3(to_ver)
            && current >= target
            && fs::remove_file(&state_path).is_ok()
        {
            report.completed_upgrade = Some((from_ver.to_string(), to_ver.to_string()));
        }
    }

    let Ok(entries) = fs::read_dir(&updates) else {
        return report;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if is_symlink_or_reparse(&path) {
            continue;
        }
        let Ok(meta) = fs::symlink_metadata(&path) else {
            continue;
        };
        if !meta.is_dir() {
            continue;
        }
        let Some(name) = entry.file_name().to_str().map(str::to_string) else {
            continue;
        };
        let Ok(ver) = parse_semver3(&name) else {
            continue;
        };
        if ver <= current && remove_dir_no_follow(&path) {
            report.pruned_versions.push(name);
        }
    }
    report.pruned_versions.sort();
    report
}

/// Remove `<install_dir>\.stardive-rollback` ONLY when it contains the installer's
/// `.discarded` marker proving that an upgrade completed and only post-install
/// leftover cleanup remained. Never removes a genuine interrupted-upgrade backup
/// and never follows symlinks or NTFS reparse points.
pub fn reclaim_discarded_rollback_dir(install_dir: &Path) -> bool {
    if is_symlink_or_reparse(install_dir) {
        return false;
    }
    let rollback = install_dir.join(ROLLBACK_DIR_NAME);
    if is_symlink_or_reparse(&rollback) {
        return false;
    }
    let Ok(rb_meta) = fs::symlink_metadata(&rollback) else {
        return false;
    };
    if !rb_meta.is_dir() {
        return false;
    }
    let marker = rollback.join(ROLLBACK_DISCARDED_MARKER);
    let Ok(marker_meta) = fs::symlink_metadata(&marker) else {
        return false;
    };
    if marker_meta.file_type().is_symlink()
        || (marker_meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0
        || !marker_meta.is_file()
        || marker_meta.len() > MAX_MARKER_BYTES
    {
        return false;
    }
    remove_dir_no_follow(&rollback)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_home(tag: &str) -> PathBuf {
        let nonce = freefall_client_core::owner::random_hex().unwrap_or_else(|_| "0".into());
        let dir = std::env::temp_dir().join(format!(
            "stardive-update-cleanup-{tag}-{}-{}",
            std::process::id(),
            &nonce[..8]
        ));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn records_state_confirms_completed_upgrade_and_prunes_stale_installers_only() {
        let home = temp_home("confirm-prune");
        let updates = home.join(".stardive").join("updates");

        // Stage three version directories: older (0.0.28), target (0.0.29), and future (0.0.30).
        for ver in ["0.0.28", "0.0.29", "0.0.30"] {
            let vdir = updates.join(ver);
            fs::create_dir_all(&vdir).unwrap();
            fs::write(vdir.join("StarDive-windows-x64.exe"), b"fake-exe").unwrap();
            fs::write(vdir.join("verified.json"), format!(r#"{{"version":"{ver}"}}"#)).unwrap();
        }

        // Record pending upgrade 0.0.28 -> 0.0.29 before launching installer.
        let state = record_pending_installer_update(&home, "0.0.28", "0.0.29").unwrap();
        assert!(state.is_file());

        // Still running 0.0.28 (upgrade cancelled or not yet completed):
        // state remains pending, 0.0.28 is pruned, 0.0.29 & 0.0.30 remain intact.
        let before = reclaim_completed_update_artifacts(&home, "0.0.28");
        assert_eq!(before.completed_upgrade, None);
        assert_eq!(before.pruned_versions, vec!["0.0.28".to_string()]);
        assert!(state.is_file());
        assert!(!updates.join("0.0.28").exists());
        assert!(updates.join("0.0.29").is_dir());
        assert!(updates.join("0.0.30").is_dir());

        // Running upgraded 0.0.29: confirms upgrade, removes state, prunes 0.0.29, keeps 0.0.30.
        let after = reclaim_completed_update_artifacts(&home, "0.0.29");
        assert_eq!(
            after.completed_upgrade,
            Some(("0.0.28".to_string(), "0.0.29".to_string()))
        );
        assert_eq!(after.pruned_versions, vec!["0.0.29".to_string()]);
        assert!(!state.exists());
        assert!(!updates.join("0.0.29").exists());
        assert!(updates.join("0.0.30").is_dir());

        // Subsequent launch on 0.0.29 is a clean no-op.
        let idle = reclaim_completed_update_artifacts(&home, "0.0.29");
        assert_eq!(idle, UpdateCleanupReport::default());
        assert!(updates.join("0.0.30").is_dir());

        let _ = fs::remove_dir_all(home);
    }

    #[test]
    fn record_rejects_downgrade_or_invalid_version() {
        let home = temp_home("reject-downgrade");
        assert!(record_pending_installer_update(&home, "0.0.29", "0.0.29").is_err());
        assert!(record_pending_installer_update(&home, "0.0.29", "0.0.28").is_err());
        assert!(record_pending_installer_update(&home, "0.0.29", "../evil").is_err());
        let _ = fs::remove_dir_all(home);
    }

    #[test]
    fn reclaim_discarded_rollback_dir_only_removes_marked_backups() {
        let install_dir = temp_home("rollback-cleanup");
        let rollback = install_dir.join(ROLLBACK_DIR_NAME);
        fs::create_dir_all(rollback.join("brain-prev")).unwrap();
        fs::write(rollback.join("manifest.txt"), b"brain-prev\tbrain\n").unwrap();
        fs::write(rollback.join("brain-prev").join("old.pyd"), b"locked").unwrap();

        // Without `.discarded` marker (genuine interrupted install): must stay untouched.
        assert!(!reclaim_discarded_rollback_dir(&install_dir));
        assert!(rollback.is_dir());
        assert!(rollback.join("manifest.txt").is_file());

        // With `.discarded` marker (post-success leftover): removed cleanly.
        fs::write(rollback.join(ROLLBACK_DISCARDED_MARKER), b"discarded\r\n").unwrap();
        assert!(reclaim_discarded_rollback_dir(&install_dir));
        assert!(!rollback.exists());

        let _ = fs::remove_dir_all(install_dir);
    }
}
