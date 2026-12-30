"""Windows equivalent of FreefallCore/Memory.swift, stored in global ~/.stardive/memory.bin."""

from __future__ import annotations

from contextlib import suppress
import json
import re
import uuid
from pathlib import Path

from freefall.raixis_auth import _windows_session_bytes

from . import windows_storage as storage

_LIMIT = 12
_PROVIDER_ORDER = (
    "raixis",
    "ark",
    "ollama",
    "openai-compatible",
    "deepseek",
    "bailian",
    "openai",
    "anthropic",
    "gemini",
    "openrouter",
    "chatgpt",
)
ALLOWED_PROVIDERS = frozenset(_PROVIDER_ORDER)
_SENSITIVE = re.compile(
    r"password|passwd|passcode|api[\s_-]*key|secret|token|private[\s_-]*key|credential|"
    r"密码|口令|验证码|密钥|令牌|私钥|助记词|银行卡号|身份证号",
    re.I,
)
_KEY = re.compile(r"(?:sk-|gh[pousr]_|github_pat_|akia|eyj)[a-z0-9_./+=-]{6,}", re.I)
_REMEMBER = re.compile(r"^(?:remember(?: that|:)?\s+|(?:请帮我记住|帮我记住|请记住|记住|记一下|备忘)[\s:：,，]*)", re.I)
_STATED = re.compile(
    r"^(?:i (?:prefer|always|never|like|use) |call me |always |never |my name is |"
    r"我习惯|我喜欢|我偏好|我常用|我平时用|我一般用|我通常|以后都|以后请|以后用|以后别|以后不要|"
    r"总是|始终|永远|默认|叫我|请叫我|我叫|我的名字是).",
    re.I,
)


def clean(text, limit=200):
    if not isinstance(text, str) or _SENSITIVE.search(text) or _KEY.search(text):
        return ""
    words = []
    for word in text.split():
        core = word.strip(".,:;()[]{}'\"<>，。；：！“”")
        if (
            len(core) >= 20
            and re.fullmatch(r"[\w./+=-]+", core)
            and any(c.isalpha() for c in core)
            and any(c.isdigit() for c in core)
        ):
            continue
        words.append(word)
    return " ".join(words)[:limit]


def preference(text):
    text = text.strip()
    if match := _REMEMBER.match(text):
        return text[match.end() :].strip()
    return text if _STATED.match(text) else ""


def _recent(items, text):
    return [text, *(t for t in items if t.casefold() != text.casefold())][:_LIMIT]


def _decode(raw, tag):
    if not raw:
        raise ValueError("empty memory")
    plain = _windows_session_bytes(raw, protect=False)
    if not plain.startswith(tag):
        raise ValueError("invalid memory tag")
    data = json.loads(plain[len(tag) :])
    if not isinstance(data, dict):
        raise ValueError("invalid memory format")
    for key in ("tasks", "preferences"):
        entries = data.get(key)
        if (
            not isinstance(entries, list)
            or len(entries) > _LIMIT
            or not all(isinstance(t, str) and 0 < len(t) <= 200 for t in entries)
        ):
            raise ValueError("invalid memory entries")
    return data


def _encode(data, tag):
    return _windows_session_bytes(tag + json.dumps(data, ensure_ascii=False, allow_nan=False).encode(), protect=True)


def _merge_unique(groups):
    out = []
    seen = set()
    for entries in groups:
        for item in entries:
            key = item.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(item)
            if len(out) >= _LIMIT:
                return out
    return out


class Memory:
    def __init__(self, provider: str = "raixis", *, recover=True, load=True):
        if not isinstance(provider, str) or provider not in ALLOWED_PROVIDERS:
            raise ValueError("invalid memory provider")
        self.provider = provider
        self.path = Path.home() / ".stardive" / "memory.bin"
        self.tag = b"stardive-memory-global-v1\0"
        self.pending = self.path.with_suffix(".pending.bin")
        self.retry_tag = b"stardive-memory-global-pending-v1\0"
        self.loaded = False
        if not load:
            return  # One-shot writers load the latest snapshot inside update().
        with storage.locked(self.path) as raw:
            self._reload(raw)
            if recover:
                self._recover()

    def _migrate_legacy(self):
        parent = self.path.parent
        scan_order = (self.provider, *(p for p in _PROVIDER_ORDER if p != self.provider))
        valid = []
        for p in scan_order:
            legacy_path = parent / f"memory-{p}.bin"
            try:
                lraw = storage.read_existing(legacy_path)
            except OSError:
                continue
            if lraw is None:
                continue
            try:
                ldata = _decode(lraw, f"stardive-memory-{p}-v1\0".encode())
            except (OSError, ValueError, json.JSONDecodeError):
                continue
            if not isinstance(ldata.get("enabled"), bool):
                continue
            valid.append((p, ldata))
        if not valid:
            return None
        first_prov, first_data = valid[0]
        if first_prov == self.provider:
            enabled = first_data["enabled"]
        else:
            enabled = False if any(d["enabled"] is False for _, d in valid) else True
        meta = {k: v for k, v in first_data.items() if k not in ("enabled", "tasks", "preferences")}
        return {
            **meta,
            "enabled": enabled,
            "tasks": _merge_unique([d["tasks"] for _, d in valid]),
            "preferences": _merge_unique([d["preferences"] for _, d in valid]),
        }

    def _unlink_legacy_files(self):
        parent = self.path.parent
        for p in _PROVIDER_ORDER:
            with suppress(OSError):
                (parent / f"memory-{p}.bin").unlink(missing_ok=True)
            with suppress(OSError):
                (parent / f"memory-{p}.pending.bin").unlink(missing_ok=True)

    def _reload(self, raw):
        self._raw = raw
        if raw is not None:
            self._data = _decode(raw, self.tag)
        else:
            self._data = self._migrate_legacy() or dict(enabled=True, tasks=[], preferences=[])
        if not isinstance(self._data.get("enabled"), bool):
            raise ValueError("invalid memory format")
        self.enabled = self._data["enabled"]
        self.tasks = self._data["tasks"].copy()
        self.preferences = self._data["preferences"].copy()
        self.loaded = True

    def _retry(self):
        raw = storage.read_existing(self.pending)
        if raw is not None:
            pending = _decode(raw, self.retry_tag)
            if not isinstance(pending.get("id"), str):
                raise ValueError("invalid retry id")
            if (
                self.enabled
                and pending.get("epoch") == self._data.get("_storageEpoch")
                and pending["id"] != self._data.get("_appliedRetry")
            ):
                return raw, pending
        return raw, None

    def _stage(self, task, pref):
        # Only cleaned additions may be replayed, never a settings snapshot.
        raw, pending = self._retry()
        pending = pending or dict(tasks=[], preferences=[], epoch=self._data.get("_storageEpoch"))
        pending["id"] = uuid.uuid4().hex
        if task:
            pending["tasks"] = _recent(pending["tasks"], task)
        if pref:
            pending["preferences"] = _recent(pending["preferences"], pref)
        storage.replace(self.pending, _encode(pending, self.retry_tag), raw)

    def _recover(self):
        raw, pending = self._retry()
        if pending:
            for task in reversed(pending["tasks"]):
                self.tasks = _recent(self.tasks, task)
            for pref in reversed(pending["preferences"]):
                self.preferences = _recent(self.preferences, pref)
            self._save(_appliedRetry=pending["id"])
        if raw is not None:
            self._discard(raw)

    def _discard(self, raw):
        try:
            if storage.read_existing(self.pending) == raw:
                self.pending.unlink(missing_ok=True)
        except OSError:
            pass  # committed id / epoch prevents replay even if cleanup fails

    def snapshot(self):
        return dict(enabled=self.enabled, tasks=self.tasks, preferences=self.preferences)

    def _save(self, **fields):
        data = {**self._data, **self.snapshot(), **fields}
        raw = _encode(data, self.tag)
        storage.replace(self.path, raw, self._raw)
        self._raw = raw
        self._data = data

    def update(self, req):
        with storage.locked(self.path) as raw:
            self._reload(raw)
            reset = req.get("action") == "clear" or (req.get("action") == "toggle" and req.get("enabled") is False)
            if not reset:
                self._recover()
            try:
                result = self._update(req, reset)
            except Exception:
                self._reload(self._raw)
                raise
            if reset:
                try:
                    self.pending.unlink(missing_ok=True)
                except OSError:
                    pass  # reset epoch was durably recorded first
            if req.get("action") == "clear":
                self._unlink_legacy_files()
            return result

    def _update(self, req, reset):
        action, text = req.get("action"), req.get("text")
        if action == "read":
            return self.snapshot()
        if action == "toggle" and isinstance(req.get("enabled"), bool):
            self.enabled = req["enabled"]
        elif action == "add" and clean(text) and (value := clean(preference(text) or text)):
            self.preferences = _recent(self.preferences, value)
        elif action == "edit":
            old_text = req.get("old_text")
            if not isinstance(old_text, str) or old_text not in self.preferences:
                raise ValueError("missing preference to edit")
            if not clean(text) or not (value := clean(preference(text) or text)):
                raise ValueError("invalid memory change")
            idx = self.preferences.index(old_text)
            self.preferences[idx] = value
            deduped = []
            for i, item in enumerate(self.preferences):
                if i != idx and item.casefold() == value.casefold():
                    continue
                deduped.append(item)
            self.preferences = deduped[:_LIMIT]
        elif action == "remove" and req.get("kind") in ("tasks", "preferences"):
            getattr(self, req["kind"]).remove(text)
        elif action == "clear":
            self.tasks.clear()
            self.preferences.clear()
        else:
            raise ValueError("invalid memory change")
        try:
            self._save(**({"_storageEpoch": uuid.uuid4().hex} if reset else {}))
        except OSError:
            if action == "add" and self.enabled:
                self._stage("", value)
            raise
        return self.snapshot()

    def record(self, title):
        if not (task := clean(title)):
            return
        with storage.locked(self.path) as raw:
            self._reload(raw)
            if not self.enabled:
                return
            pref = clean(preference(title))
            try:
                self._recover()
                self.tasks = _recent(self.tasks, task)
                if pref:
                    self.preferences = _recent(self.preferences, pref)
                self._save()
            except OSError:
                self._reload(self._raw)
                self._stage(task, pref)
                raise

    def context(self):
        if not self.enabled:
            return ""
        lines = []
        if self.preferences:
            lines.append("Stated preferences: " + " | ".join(self.preferences))
        if self.tasks:
            lines.append("Recent tasks (newest first): " + " | ".join(self.tasks))
        return "\n".join(lines)[:1500]
