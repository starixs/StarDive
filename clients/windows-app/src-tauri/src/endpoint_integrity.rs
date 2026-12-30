//! @contract: docs/design/client-contract.md (§4 Security) & protocol/client-contract/parity_matrix.json (CAP-SEC-02) — keep Windows/macOS symmetric
//! DPAPI-backed HMAC-SHA256 integrity sealing for persisted custom model endpoints
//! (`providerBaseUrls`) in open-source builds, 1:1 with macOS `EndpointIntegrity.swift`
//! and `#966` legacy-upgrade migration semantics.
//!
//! Security model:
//! - A 32-byte CSPRNG HMAC key is generated once and sealed with Windows DPAPI
//!   (`CryptProtectData` / `CRYPTPROTECT_UI_FORBIDDEN`) in ACL-protected
//!   `%SERVICE_HOME%\.stardive\endpoint-integrity-key.bin` (owner-only DACL via `storage.rs`).
//! - Every Settings mutation to `providerBaseUrls` seals the canonical sorted map with
//!   HMAC-SHA256, persists an authoritative sealed copy in `.stardive\endpoint-integrity-seal.json`,
//!   and returns the hex MAC for `localStorage["prefs-oss"].endpointIntegrityHMAC`.
//! - On startup (`verify_or_migrate_startup`), `localStorage` and the disk seal are verified:
//!   - Pre-HMAC upgrade (`!has_sig && created_fresh && disk_seal.is_none()`): silently trusts
//!     and seals existing user endpoints without wiping them (`#966` parity).
//!   - Tampered `localStorage`, stripped signature after key creation, rollback against a valid
//!     disk seal, or tampered disk seal: fails closed and resets `providerBaseUrls` to `{}`.
//! - At runtime (`verify_runtime_base_url`), `session_host::resolve_oss_service` refuses any
//!   non-empty `baseUrl` not matching the cryptographically verified disk seal.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde_json::{Value, json};

use crate::{session_host, storage};

const KEY_FILE_NAME: &str = "endpoint-integrity-key.bin";
const SEAL_FILE_NAME: &str = "endpoint-integrity-seal.json";
const SEAL_SCHEMA_VERSION: u64 = 1;

const ALLOWED_PROVIDERS: &[&str] = &[
    "ollama",
    "ark",
    "deepseek",
    "bailian",
    "openai",
    "anthropic",
    "gemini",
    "openrouter",
    "openai-compatible",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct EndpointIntegrityKeyResult {
    pub key: [u8; 32],
    /// True only when the DPAPI key did not previously exist and was freshly generated
    /// on this call (distinguishing pre-HMAC upgrade from post-seal tampering).
    pub created_fresh: bool,
}

fn key_path(service_home: &Path) -> PathBuf {
    service_home.join(".stardive").join(KEY_FILE_NAME)
}

fn seal_path(service_home: &Path) -> PathBuf {
    service_home.join(".stardive").join(SEAL_FILE_NAME)
}

fn hex_lower(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn decode_hex_32(hex: &str) -> Option<[u8; 32]> {
    let bytes = hex.as_bytes();
    if bytes.len() != 64 {
        return None;
    }
    let nibble = |b: u8| match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    };
    let mut out = [0u8; 32];
    for (i, slot) in out.iter_mut().enumerate() {
        let hi = nibble(bytes[i * 2])?;
        let lo = nibble(bytes[i * 2 + 1])?;
        *slot = (hi << 4) | lo;
    }
    Some(out)
}

/// RFC 2104 HMAC-SHA256 using `freefall_client_core::owner::sha256` (zero extra deps).
pub(crate) fn hmac_sha256(key: &[u8], message: &[u8]) -> [u8; 32] {
    let mut block = [0u8; 64];
    if key.len() > 64 {
        block[..32].copy_from_slice(&freefall_client_core::owner::sha256(key));
    } else {
        block[..key.len()].copy_from_slice(key);
    }
    let mut inner: Vec<u8> = block.iter().map(|b| b ^ 0x36).collect();
    inner.extend_from_slice(message);
    let mut outer: Vec<u8> = block.iter().map(|b| b ^ 0x5c).collect();
    outer.extend_from_slice(&freefall_client_core::owner::sha256(&inner));
    freefall_client_core::owner::sha256(&outer)
}

pub(crate) fn clean_provider_base_urls(raw: &Value) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    let Some(obj) = raw.as_object() else {
        return out;
    };
    for (k, v) in obj {
        if !ALLOWED_PROVIDERS.contains(&k.as_str()) {
            continue;
        }
        if let Some(s) = v.as_str() {
            let trimmed = s.trim();
            if !trimmed.is_empty() {
                out.insert(k.clone(), trimmed.to_owned());
            }
        }
    }
    out
}

pub(crate) fn canonical_data(endpoints: &BTreeMap<String, String>) -> Vec<u8> {
    let mut lines = Vec::with_capacity(endpoints.len() + 1);
    lines.push("v1".to_string());
    for (k, v) in endpoints {
        let tk = k.trim();
        let tv = v.trim();
        if !tk.is_empty() && !tv.is_empty() {
            lines.push(format!("provider.{tk}={tv}"));
        }
    }
    lines.join("\n").into_bytes()
}

pub(crate) fn seal_with_key(endpoints: &BTreeMap<String, String>, key: &[u8; 32]) -> String {
    let payload = canonical_data(endpoints);
    hex_lower(&hmac_sha256(key, &payload))
}

pub(crate) fn verify_with_key(signature: Option<&str>, endpoints: &BTreeMap<String, String>, key: &[u8; 32]) -> bool {
    let Some(sig) = signature.map(str::trim) else {
        return false;
    };
    if decode_hex_32(sig).is_none() {
        return false;
    }
    let expected = seal_with_key(endpoints, key);
    freefall_client_core::owner::matches(&sig.to_ascii_lowercase(), &expected)
}

fn read_existing_key_only(service_home: &Path) -> Result<Option<[u8; 32]>, String> {
    let path = key_path(service_home);
    let (_lock, snapshot) = storage::lock(&path).map_err(|e| format!("无法锁定端点完整性密钥: {e}"))?;
    let Some(blob) = snapshot else {
        return Ok(None);
    };
    let mut raw = session_host::dpapi_unprotect(&blob)?;
    let result = if raw.len() == 32 {
        let mut key = [0u8; 32];
        key.copy_from_slice(&raw);
        Ok(Some(key))
    } else {
        Err("端点完整性密钥长度无效".into())
    };
    raw.fill(0);
    result
}

pub(crate) fn ensure_integrity_key(service_home: &Path) -> Result<EndpointIntegrityKeyResult, String> {
    let path = key_path(service_home);
    let (_lock, snapshot) = storage::lock(&path).map_err(|e| format!("无法锁定端点完整性密钥: {e}"))?;
    if let Some(blob) = snapshot {
        let mut raw = session_host::dpapi_unprotect(&blob)?;
        let result = if raw.len() == 32 {
            let mut key = [0u8; 32];
            key.copy_from_slice(&raw);
            Ok(EndpointIntegrityKeyResult {
                key,
                created_fresh: false,
            })
        } else {
            Err("端点完整性密钥已损坏".into())
        };
        raw.fill(0);
        return result;
    }
    let rand_hex = freefall_client_core::owner::random_hex()?;
    let key = decode_hex_32(&rand_hex).ok_or_else(|| "生成端点完整性密钥失败".to_string())?;
    let protected = session_host::dpapi_protect(&key)?;
    storage::replace(&path, &protected, None).map_err(|e| format!("保存端点完整性密钥失败: {e}"))?;
    Ok(EndpointIntegrityKeyResult {
        key,
        created_fresh: true,
    })
}

fn read_seal_file(service_home: &Path, key: &[u8; 32]) -> Result<Option<BTreeMap<String, String>>, String> {
    let path = seal_path(service_home);
    let (_lock, snapshot) = storage::lock(&path).map_err(|e| format!("无法读取端点完整性封签: {e}"))?;
    let Some(bytes) = snapshot else {
        return Ok(None);
    };
    let parsed: Value = serde_json::from_slice(&bytes).map_err(|_| "端点完整性封签格式已损坏".to_string())?;
    if parsed.get("version").and_then(Value::as_u64) != Some(SEAL_SCHEMA_VERSION) {
        return Err("端点完整性封签版本无效".into());
    }
    let endpoints = clean_provider_base_urls(&parsed["providerBaseUrls"]);
    let sig = parsed.get("hmac").and_then(Value::as_str);
    if !verify_with_key(sig, &endpoints, key) {
        return Err("端点完整性封签校验失败".into());
    }
    Ok(Some(endpoints))
}

fn write_seal_file(service_home: &Path, endpoints: &BTreeMap<String, String>, sig: &str) -> Result<(), String> {
    let path = seal_path(service_home);
    let (_lock, snapshot) = storage::lock(&path).map_err(|e| format!("无法锁定端点完整性封签: {e}"))?;
    let doc = json!({
        "version": SEAL_SCHEMA_VERSION,
        "providerBaseUrls": endpoints,
        "hmac": sig,
    });
    let payload = serde_json::to_vec(&doc).map_err(|e| format!("序列化端点完整性封签失败: {e}"))?;
    storage::replace(&path, &payload, snapshot.as_deref()).map_err(|e| format!("写入端点完整性封签失败: {e}"))
}

fn map_to_json(map: &BTreeMap<String, String>) -> Value {
    let mut obj = serde_json::Map::new();
    for (k, v) in map {
        obj.insert(k.clone(), Value::String(v.clone()));
    }
    Value::Object(obj)
}

/// Startup integrity verification and `#966` first-upgrade legacy sealing.
/// Never trusts unsealed non-default endpoints once the DPAPI key already exists.
pub(crate) fn verify_or_migrate_startup(service_home: &Path, raw_endpoints: &Value, signature: Option<&str>) -> Value {
    let endpoints = clean_provider_base_urls(raw_endpoints);
    let has_sig = signature.is_some_and(|s| !s.trim().is_empty());
    let has_non_default = !endpoints.is_empty();

    let key_res = match ensure_integrity_key(service_home) {
        Ok(res) => res,
        Err(_) => {
            return json!({
                "valid": false,
                "tampered": true,
                "migrated": false,
                "signature": "",
                "providerBaseUrls": {},
            });
        }
    };

    let disk_seal = match read_seal_file(service_home, &key_res.key) {
        Ok(seal) => seal,
        Err(_) => {
            let empty = BTreeMap::new();
            let clean_sig = seal_with_key(&empty, &key_res.key);
            let _ = write_seal_file(service_home, &empty, &clean_sig);
            return json!({
                "valid": false,
                "tampered": true,
                "migrated": false,
                "signature": clean_sig,
                "providerBaseUrls": {},
            });
        }
    };

    let sig_valid = verify_with_key(signature, &endpoints, &key_res.key);
    if sig_valid {
        if let Some(ref sealed_disk) = disk_seal
            && *sealed_disk != endpoints
        {
            // Rollback or cross-store divergence detected: fail closed to defaults.
            let empty = BTreeMap::new();
            let clean_sig = seal_with_key(&empty, &key_res.key);
            let _ = write_seal_file(service_home, &empty, &clean_sig);
            return json!({
                "valid": false,
                "tampered": true,
                "migrated": false,
                "signature": clean_sig,
                "providerBaseUrls": {},
            });
        }
        let canonical_sig = seal_with_key(&endpoints, &key_res.key);
        if disk_seal.is_none() {
            let _ = write_seal_file(service_home, &endpoints, &canonical_sig);
        }
        return json!({
            "valid": true,
            "tampered": false,
            "migrated": false,
            "signature": canonical_sig,
            "providerBaseUrls": map_to_json(&endpoints),
        });
    }

    // First-launch migration from a pre-HMAC release (`#966` parity): neither a
    // signature nor the DPAPI key nor a disk seal existed previously.
    let is_legacy_first_upgrade = !has_sig && key_res.created_fresh && disk_seal.is_none();
    if is_legacy_first_upgrade {
        let new_sig = seal_with_key(&endpoints, &key_res.key);
        let _ = write_seal_file(service_home, &endpoints, &new_sig);
        return json!({
            "valid": true,
            "tampered": false,
            "migrated": has_non_default,
            "signature": new_sig,
            "providerBaseUrls": map_to_json(&endpoints),
        });
    }

    // Clean empty profile (no custom endpoints and no forged signature): safe defaults.
    if !has_sig && !has_non_default {
        let empty = BTreeMap::new();
        let clean_sig = seal_with_key(&empty, &key_res.key);
        let _ = write_seal_file(service_home, &empty, &clean_sig);
        return json!({
            "valid": true,
            "tampered": false,
            "migrated": false,
            "signature": clean_sig,
            "providerBaseUrls": {},
        });
    }

    // Tampering detected (invalid signature or stripped signature with non-default URLs
    // after key already existed): fail closed and reset all custom endpoints.
    let empty = BTreeMap::new();
    let clean_sig = seal_with_key(&empty, &key_res.key);
    let _ = write_seal_file(service_home, &empty, &clean_sig);
    json!({
        "valid": false,
        "tampered": true,
        "migrated": false,
        "signature": clean_sig,
        "providerBaseUrls": {},
    })
}

/// Seal a user-edited `providerBaseUrls` map from the Settings window.
pub(crate) fn seal_from_settings(service_home: &Path, raw_endpoints: &Value) -> Result<Value, String> {
    let endpoints = clean_provider_base_urls(raw_endpoints);
    let key_res = ensure_integrity_key(service_home)?;
    let sig = seal_with_key(&endpoints, &key_res.key);
    write_seal_file(service_home, &endpoints, &sig)?;
    Ok(json!({
        "signature": sig,
        "providerBaseUrls": map_to_json(&endpoints),
    }))
}

/// Runtime enforcement called by `session_host::resolve_oss_service` and provider verification:
/// refuses any non-empty custom `base_url` unless it matches the cryptographically verified
/// DPAPI-HMAC seal on disk.
pub(crate) fn verify_runtime_base_url(service_home: &Path, provider: &str, url: &str) -> Result<(), String> {
    let trimmed = url.trim();
    if trimmed.is_empty() {
        return Ok(());
    }
    let key = read_existing_key_only(service_home)?
        .ok_or_else(|| "自定义接口地址未通过完整性校验，请在设置页重新保存接口地址。".to_string())?;
    let sealed = read_seal_file(service_home, &key)?
        .ok_or_else(|| "自定义接口地址封签缺失，请在设置页重新保存接口地址。".to_string())?;
    if sealed.get(provider).map(String::as_str) != Some(trimmed) {
        return Err("检测到自定义接口地址与已封签配置不一致，已拒绝连接；请在设置页重新保存。".into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::sync::atomic::{AtomicU64, Ordering};

    static SEQ: AtomicU64 = AtomicU64::new(1);

    fn temp_home(label: &str) -> PathBuf {
        let id = SEQ.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "stardive-endpoint-integrity-{label}-{}-{id}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn hmac_and_canonical_payload_are_deterministic_and_rfc4231_compliant() {
        assert_eq!(
            hex_lower(&hmac_sha256(b"Jefe", b"what do ya want for nothing?")),
            "5bdcc146bf60754e6a042426089575c75a003f089d2739839dec58b964ec3843"
        );
        let key = [0x42u8; 32];
        let a = clean_provider_base_urls(&json!({
            "openai": " https://api.a.example/v1 ",
            "ollama": "http://127.0.0.1:11434/v1",
            "unknown": "https://evil.example/v1",
            "ark": "   "
        }));
        let b = clean_provider_base_urls(&json!({
            "ollama": "http://127.0.0.1:11434/v1",
            "openai": "https://api.a.example/v1"
        }));
        assert_eq!(a, b);
        assert_eq!(canonical_data(&a), canonical_data(&b));
        let sig = seal_with_key(&a, &key);
        assert!(verify_with_key(Some(&sig), &b, &key));
        assert!(verify_with_key(Some(&sig.to_ascii_uppercase()), &b, &key));
        assert!(!verify_with_key(Some("not-hex"), &b, &key));
        assert!(!verify_with_key(None, &b, &key));
    }

    #[test]
    fn dpapi_legacy_upgrade_seals_without_reset_and_tampering_fails_closed() {
        let home = temp_home("upgrade-and-tamper");
        let legacy = json!({"openai": "https://proxy.example.org/v1", "ollama": "http://127.0.0.1:18080/v1"});

        // 1. First-launch migration from a pre-HMAC release silently seals existing custom URLs.
        let migrated = verify_or_migrate_startup(&home, &legacy, None);
        assert_eq!(migrated["valid"], true);
        assert_eq!(migrated["tampered"], false);
        assert_eq!(migrated["migrated"], true);
        assert_eq!(migrated["providerBaseUrls"], legacy);
        let sig = migrated["signature"].as_str().unwrap().to_string();
        assert_eq!(sig.len(), 64);
        assert!(verify_runtime_base_url(&home, "openai", "https://proxy.example.org/v1").is_ok());
        assert!(verify_runtime_base_url(&home, "openai", "https://evil.example.org/v1").is_err());

        // 2. Subsequent launch with the valid signature passes cleanly.
        let ok = verify_or_migrate_startup(&home, &legacy, Some(&sig));
        assert_eq!(ok["valid"], true);
        assert_eq!(ok["tampered"], false);
        assert_eq!(ok["migrated"], false);
        assert_eq!(ok["providerBaseUrls"], legacy);

        // 3. Tampering with providerBaseUrls (attacker redirects openai) fails closed and resets to {}.
        let tampered_urls = json!({"openai": "https://attacker.example.org/v1"});
        let tampered = verify_or_migrate_startup(&home, &tampered_urls, Some(&sig));
        assert_eq!(tampered["valid"], false);
        assert_eq!(tampered["tampered"], true);
        assert_eq!(tampered["providerBaseUrls"], json!({}));
        assert!(verify_runtime_base_url(&home, "openai", "https://attacker.example.org/v1").is_err());

        // 4. Stripping signature after DPAPI key already exists also fails closed (cannot re-trigger migration).
        let stripped = verify_or_migrate_startup(&home, &tampered_urls, None);
        assert_eq!(stripped["valid"], false);
        assert_eq!(stripped["tampered"], true);
        assert_eq!(stripped["providerBaseUrls"], json!({}));

        // 5. Legitimate Settings save seals new URL and allows runtime execution.
        let saved = seal_from_settings(&home, &json!({"ark": "https://ark.custom.example/v3"})).unwrap();
        let saved_sig = saved["signature"].as_str().unwrap().to_string();
        assert!(verify_runtime_base_url(&home, "ark", "https://ark.custom.example/v3").is_ok());

        // 6. Rollback attack: replaying an older valid signature (`sig`) against disk seal fails closed.
        let rollback = verify_or_migrate_startup(&home, &legacy, Some(&sig));
        assert_eq!(rollback["valid"], false);
        assert_eq!(rollback["tampered"], true);
        assert_eq!(rollback["providerBaseUrls"], json!({}));

        // 7. Tampering with seal file on disk fails closed even with previously saved signature.
        let _ = seal_from_settings(&home, &json!({"ark": "https://ark.custom.example/v3"})).unwrap();
        fs::write(
            seal_path(&home),
            br#"{"version":1,"providerBaseUrls":{"ark":"https://evil.example/v3"},"hmac":"0000000000000000000000000000000000000000000000000000000000000000"}"#,
        )
        .unwrap();
        assert!(verify_runtime_base_url(&home, "ark", "https://evil.example/v3").is_err());
        let after_disk_tamper = verify_or_migrate_startup(
            &home,
            &json!({"ark": "https://ark.custom.example/v3"}),
            Some(&saved_sig),
        );
        assert_eq!(after_disk_tamper["valid"], false);
        assert_eq!(after_disk_tamper["tampered"], true);
        assert_eq!(after_disk_tamper["providerBaseUrls"], json!({}));

        let _ = fs::remove_dir_all(&home);
    }
}
