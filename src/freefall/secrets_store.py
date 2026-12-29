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
_API_KEYS: dict[str, str] = {}
_RAIXIS_SESSION: str | None = None
_RAIXIS_SESSION_DIRTY = False
_MEMORY_KEY: bytes | None = None


def is_app_keychain_owned() -> bool:
    return (os.environ.get(KEYCHAIN_OWNER_ENV) or "").strip().lower() == "app"


def reset() -> None:
    """Clear all in-memory secrets (intended for unit tests)."""
    global _LOADED, _OWNER_TOKEN, _RAIXIS_SESSION, _RAIXIS_SESSION_DIRTY, _MEMORY_KEY
    with _LOCK:
        _LOADED = False
        _OWNER_TOKEN = None
        _API_KEYS.clear()
        _RAIXIS_SESSION = None
        _RAIXIS_SESSION_DIRTY = False
        _MEMORY_KEY = None


def apply_payload(data: dict[str, Any]) -> None:
    """Store parsed secret fields in memory (never mutating ``os.environ``)."""
    global _LOADED, _OWNER_TOKEN, _RAIXIS_SESSION, _RAIXIS_SESSION_DIRTY, _MEMORY_KEY
    if not isinstance(data, dict):
        return
    with _LOCK:
        _LOADED = True
        token = data.get("owner_token")
        if isinstance(token, str) and len(token.strip()) >= 32:
            _OWNER_TOKEN = token.strip()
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
        raw_mem_key = data.get("memory_key")
        if isinstance(raw_mem_key, str) and raw_mem_key.strip():
            decoded = _decode_memory_key(raw_mem_key.strip())
            if decoded is not None:
                _MEMORY_KEY = decoded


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
        _RAIXIS_SESSION = encoded.strip()
        _RAIXIS_SESSION_DIRTY = dirty


def clear_raixis_session() -> None:
    global _RAIXIS_SESSION, _RAIXIS_SESSION_DIRTY
    with _LOCK:
        _RAIXIS_SESSION = None
        _RAIXIS_SESSION_DIRTY = True


def raixis_session_dirty() -> bool:
    with _LOCK:
        return _RAIXIS_SESSION_DIRTY


def get_memory_key() -> bytes | None:
    with _LOCK:
        return _MEMORY_KEY


def set_memory_key(key: bytes) -> None:
    global _MEMORY_KEY
    with _LOCK:
        _MEMORY_KEY = key[:32] if len(key) >= 32 else None
