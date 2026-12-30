"""In-process secret store loaded from a parent app's stdin pipe.

Desktop apps launch the local brain with an open stdin pipe (also watched by
``cli.exit_with_app`` for parent-death EOF). Passing the owner token, API keys,
and macOS Keychain-owned session/memory secrets as a single JSON line over
stdin avoids placing secrets into child process environment variables (readable
via ``ps eww`` or Windows PEB inspection) and avoids shelling out to
``/usr/bin/security``.

Secrets stored here live strictly in process memory and are never written to
``os.environ``, disk, or logs.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import threading
from typing import Any

SECRETS_STDIN_ENV = "FREEFALL_SECRETS_STDIN"
KEYCHAIN_OWNER_ENV = "FREEFALL_KEYCHAIN_OWNER"
MAX_SECRETS_LINE_BYTES = 256 * 1024

_LOCK = threading.RLock()
_LOADED = False
_OWNER_TOKEN: str | None = None
_REDACT_OWNER_TOKEN: str | None = None
_API_KEYS: dict[str, str] = {}
_RAIXIS_SESSION: str | None = None
_RAIXIS_SESSION_DIRTY = False
_REDACT_RAIXIS_STRINGS: list[str] = []
_MEMORY_KEY: bytes | None = None
_REDACT_MEMORY_KEYS: list[str] = []
_RAIXIS_SYNC_SOCKET: str | None = None
_RAIXIS_SYNC_TOKEN: str | None = None
_MAX_REDACT_HISTORY = 32


def _remember_redact(bucket: list[str], value: str) -> None:
    clean = value.strip()
    if not clean:
        return
    if clean in bucket:
        bucket.remove(clean)
    bucket.append(clean)
    if len(bucket) > _MAX_REDACT_HISTORY:
        del bucket[: len(bucket) - _MAX_REDACT_HISTORY]


def _extract_raixis_session_secrets(raw: str) -> list[str]:
    clean = raw.strip()
    if not clean:
        return []
    out = [clean]
    parsed: Any = None
    for decoder in (
        lambda s: json.loads(s),
        lambda s: json.loads(base64.b64decode(s, validate=True).decode("utf-8")),
        lambda s: json.loads(bytes.fromhex(s).decode("utf-8")),
    ):
        try:
            candidate = decoder(clean)
        except (ValueError, UnicodeDecodeError, binascii.Error):
            continue
        if isinstance(candidate, dict):
            parsed = candidate
            break
    if isinstance(parsed, dict):
        for field in ("access_token", "refresh_token"):
            val = parsed.get(field)
            if isinstance(val, str) and val.strip():
                out.append(val.strip())
    return out


def is_app_keychain_owned() -> bool:
    return (os.environ.get(KEYCHAIN_OWNER_ENV) or "").strip().lower() == "app"


def reset() -> None:
    """Clear all in-memory secrets (intended for unit tests)."""
    global _LOADED, _OWNER_TOKEN, _REDACT_OWNER_TOKEN, _RAIXIS_SESSION, _RAIXIS_SESSION_DIRTY
    global _MEMORY_KEY, _RAIXIS_SYNC_SOCKET, _RAIXIS_SYNC_TOKEN
    with _LOCK:
        _LOADED = False
        _OWNER_TOKEN = None
        _REDACT_OWNER_TOKEN = None
        _API_KEYS.clear()
        _RAIXIS_SESSION = None
        _RAIXIS_SESSION_DIRTY = False
        _REDACT_RAIXIS_STRINGS.clear()
        _MEMORY_KEY = None
        _REDACT_MEMORY_KEYS.clear()
        _RAIXIS_SYNC_SOCKET = None
        _RAIXIS_SYNC_TOKEN = None


def apply_payload(data: dict[str, Any]) -> None:
    """Store parsed secret fields in memory (never mutating ``os.environ``)."""
    global _LOADED, _OWNER_TOKEN, _REDACT_OWNER_TOKEN, _RAIXIS_SESSION, _RAIXIS_SESSION_DIRTY
    global _MEMORY_KEY, _RAIXIS_SYNC_SOCKET, _RAIXIS_SYNC_TOKEN
    if not isinstance(data, dict):
        return
    with _LOCK:
        _LOADED = True
        token = data.get("owner_token")
        if isinstance(token, str) and len(token.strip()) >= 32:
            clean_tok = token.strip()
            _OWNER_TOKEN = clean_tok
            _REDACT_OWNER_TOKEN = clean_tok
        keys = data.get("keys")
        if isinstance(keys, dict):
            for name, val in keys.items():
                if isinstance(name, str) and isinstance(val, str):
                    clean_name = name.strip()
                    if clean_name and val:
                        _API_KEYS[clean_name] = val
        raw_session = data.get("raixis_session")
        if isinstance(raw_session, str) and raw_session.strip():
            _RAIXIS_SESSION = raw_session.strip()
            _RAIXIS_SESSION_DIRTY = False
            for secret in _extract_raixis_session_secrets(_RAIXIS_SESSION):
                _remember_redact(_REDACT_RAIXIS_STRINGS, secret)
        raw_mem_key = data.get("memory_key")
        if isinstance(raw_mem_key, str) and raw_mem_key.strip():
            clean_mem = raw_mem_key.strip()
            _remember_redact(_REDACT_MEMORY_KEYS, clean_mem)
            decoded = _decode_memory_key(clean_mem)
            if decoded is not None:
                _MEMORY_KEY = decoded
                _remember_redact(_REDACT_MEMORY_KEYS, base64.b64encode(decoded).decode("ascii"))
                _remember_redact(_REDACT_MEMORY_KEYS, decoded.hex())
        sync_sock = data.get("raixis_sync_socket")
        sync_tok = data.get("raixis_sync_token")
        if isinstance(sync_sock, str) and sync_sock.strip() and isinstance(sync_tok, str) and sync_tok.strip():
            _RAIXIS_SYNC_SOCKET = sync_sock.strip()
            _RAIXIS_SYNC_TOKEN = sync_tok.strip()


def _decode_memory_key(raw: str) -> bytes | None:
    try:
        b = base64.b64decode(raw.encode("ascii"), validate=True)
        if len(b) >= 32:
            return b[:32]
    except (UnicodeEncodeError, binascii.Error, ValueError):
        pass
    try:
        b = bytes.fromhex(raw)
        if len(b) >= 32:
            return b[:32]
    except ValueError:
        pass
    return None


def load_from_stdin(fd: int = 0) -> bool:
    """Read one newline-terminated JSON secret line from raw fd ``fd``.

    Reads byte-by-byte via ``os.read`` without touching ``sys.stdin.buffer`` so
    ``cli.exit_with_app`` can continue watching the exact same pipe for EOF
    without buffered-stream lock contention.
    """
    global _LOADED
    with _LOCK:
        if _LOADED:
            return True
    buf = bytearray()
    try:
        while len(buf) < MAX_SECRETS_LINE_BYTES:
            chunk = os.read(fd, 1)
            if not chunk:
                break
            if chunk == b"\n":
                break
            buf.extend(chunk)
    except OSError:
        return False
    raw = buf.decode("utf-8", errors="ignore").strip()
    if not raw:
        with _LOCK:
            _LOADED = True
        return False
    try:
        parsed = json.loads(raw)
    except ValueError:
        with _LOCK:
            _LOADED = True
        return False
    if not isinstance(parsed, dict):
        with _LOCK:
            _LOADED = True
        return False
    apply_payload(parsed)
    return True


def peek_owner_token() -> str | None:
    with _LOCK:
        return _OWNER_TOKEN


def take_owner_token() -> str | None:
    global _OWNER_TOKEN
    with _LOCK:
        token, _OWNER_TOKEN = _OWNER_TOKEN, None
        return token if token and len(token) >= 32 else None


def remember_owner_token_for_redaction(token: str) -> None:
    """Record a consumed legacy env owner token strictly for redaction."""
    global _REDACT_OWNER_TOKEN
    if isinstance(token, str) and len(token.strip()) >= 32:
        with _LOCK:
            _REDACT_OWNER_TOKEN = token.strip()


def get_api_key(name: str) -> str | None:
    with _LOCK:
        val = _API_KEYS.get(name)
        return val if val else None


def has_api_key(name: str) -> bool:
    with _LOCK:
        return bool(_API_KEYS.get(name))


def get_raixis_session() -> str | None:
    with _LOCK:
        return _RAIXIS_SESSION


def set_raixis_session(encoded: str, *, dirty: bool = True) -> None:
    global _RAIXIS_SESSION, _RAIXIS_SESSION_DIRTY
    with _LOCK:
        clean = encoded.strip()
        _RAIXIS_SESSION = clean
        _RAIXIS_SESSION_DIRTY = dirty
        for secret in _extract_raixis_session_secrets(clean):
            _remember_redact(_REDACT_RAIXIS_STRINGS, secret)


def clear_raixis_session() -> None:
    global _RAIXIS_SESSION, _RAIXIS_SESSION_DIRTY
    with _LOCK:
        _RAIXIS_SESSION = None
        _RAIXIS_SESSION_DIRTY = True


def raixis_session_dirty() -> bool:
    with _LOCK:
        return _RAIXIS_SESSION_DIRTY


def get_raixis_sync_endpoint() -> tuple[str, str] | None:
    with _LOCK:
        if _RAIXIS_SYNC_SOCKET and _RAIXIS_SYNC_TOKEN:
            return _RAIXIS_SYNC_SOCKET, _RAIXIS_SYNC_TOKEN
        return None


def set_raixis_sync_endpoint(socket_path: str | None, token: str | None) -> None:
    global _RAIXIS_SYNC_SOCKET, _RAIXIS_SYNC_TOKEN
    with _LOCK:
        clean_sock = socket_path.strip() if isinstance(socket_path, str) else ""
        clean_tok = token.strip() if isinstance(token, str) else ""
        if clean_sock and clean_tok:
            _RAIXIS_SYNC_SOCKET = clean_sock
            _RAIXIS_SYNC_TOKEN = clean_tok
        else:
            _RAIXIS_SYNC_SOCKET = None
            _RAIXIS_SYNC_TOKEN = None


def get_memory_key() -> bytes | None:
    with _LOCK:
        return _MEMORY_KEY


def set_memory_key(key: bytes) -> None:
    global _MEMORY_KEY
    with _LOCK:
        if len(key) >= 32:
            trimmed = key[:32]
            _MEMORY_KEY = trimmed
            _remember_redact(_REDACT_MEMORY_KEYS, base64.b64encode(trimmed).decode("ascii"))
            _remember_redact(_REDACT_MEMORY_KEYS, trimmed.hex())
        else:
            _MEMORY_KEY = None


def all_secret_values() -> tuple[str, ...]:
    """Return a deduplicated snapshot of non-empty secret values for redaction."""
    with _LOCK:
        values: list[str] = []
        seen: set[str] = set()

        def _add(item: str | None) -> None:
            if isinstance(item, str) and item and item not in seen:
                seen.add(item)
                values.append(item)

        for val in _API_KEYS.values():
            _add(val)
        _add(_OWNER_TOKEN)
        _add(_REDACT_OWNER_TOKEN)
        _add(_RAIXIS_SESSION)
        for item in _REDACT_RAIXIS_STRINGS:
            _add(item)
        for item in _REDACT_MEMORY_KEYS:
            _add(item)
        _add(_RAIXIS_SYNC_TOKEN)
        return tuple(values)
