"""One local operation per stdio channel. No web content chooses a binary or endpoint."""

import base64
from collections import deque
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess as sp
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native import apps, screens, u
from freefall.config import ARK_SEED, DEFAULT_BASE_URLS, RAIXIS_SEED, _is_loopback, check_base_url
from freefall.raixis_auth import _windows_session_bytes, is_official_build

ROOT = Path(__file__).resolve().parent
BOOT = ROOT / "brain" / "boot.py"
RAW_CLI = [sys.executable, "-I", "-B", "-X", "utf8", "-u", "-m", "freefall.cli"]
CLI = [sys.executable, "-I", "-B", "-X", "utf8", "-u", str(BOOT), "-m", "freefall.cli"] if BOOT.is_file() else RAW_CLI
CLIENT = ROOT / "bin/stardive-windows.exe"
RECIPIENT = "hosted services the brain sends screen, text or audio to: Raixis (planner)"
ARK_RECIPIENT = "hosted services the brain sends screen, text or audio to: Volcengine Ark (Doubao) (planner)"
DEEPSEEK_RECIPIENT = "hosted services the brain sends screen, text or audio to: DeepSeek (planner)"
OPENAI_RECIPIENT = "hosted services the brain sends screen, text or audio to: OpenAI (planner)"
ANTHROPIC_RECIPIENT = "hosted services the brain sends screen, text or audio to: Anthropic (planner)"
GEMINI_RECIPIENT = "hosted services the brain sends screen, text or audio to: Google (planner)"
OPENROUTER_RECIPIENT = "hosted services the brain sends screen, text or audio to: OpenRouter (planner)"
BAILIAN_RECIPIENT = "hosted services the brain sends screen, text or audio to: Alibaba Cloud (planner)"
LOCAL_RECIPIENT = "hosted services: none, the brain's planner, safety check and speech-to-text stay on this computer"
DEEPSEEK_FLASH = "deepseek:deepseek-flash"
BAILIAN_DEFAULT_BASE_URL = "https://maas.qianwenaiapi.com/compatible-mode/v1"
DIRECT = {
    "ark": ("火山方舟北京区", ARK_SEED, "ARK_API_KEY"),
    "deepseek": ("DeepSeek", DEEPSEEK_FLASH, "DEEPSEEK_API_KEY"),
    "bailian": ("千问", "bailian:qwen3-vl-plus", "DASHSCOPE_API_KEY"),
    "openai": ("OpenAI", "openai:gpt-6-luna", "OPENAI_API_KEY"),
    "anthropic": ("Anthropic", "anthropic:claude-haiku-5-5", "ANTHROPIC_API_KEY"),
    "gemini": ("Gemini", "gemini:gemini-3.1-flash-lite", "GEMINI_API_KEY"),
    "openrouter": ("OpenRouter", "openrouter:anthropic/claude-haiku-5.5", "OPENROUTER_API_KEY"),
    "openai-compatible": ("自定义（OpenAI 兼容）", "openai-compatible:", "OPENAI_COMPATIBLE_API_KEY"),
}
KEY_OPTIONAL_PROVIDERS = frozenset({"openai-compatible"})
KEY_OPS = frozenset({f"{p}_{act}" for p in DIRECT for act in ("status", "save", "remove", "verify")}) | frozenset(
    {"seed_status", "seed_save", "seed_remove"}
)
WATCH_KEY_OPS = frozenset({f"{p}_{act}" for p in DIRECT for act in ("remove", "verify")}) | frozenset({"seed_remove"})
RECIPIENTS = {
    "ark": ARK_RECIPIENT,
    "raixis": RECIPIENT,
    "deepseek": DEEPSEEK_RECIPIENT,
    "openai": OPENAI_RECIPIENT,
    "anthropic": ANTHROPIC_RECIPIENT,
    "gemini": GEMINI_RECIPIENT,
    "openrouter": OPENROUTER_RECIPIENT,
    "bailian": BAILIAN_RECIPIENT,
    "chatgpt": OPENAI_RECIPIENT,
    "ollama": LOCAL_RECIPIENT,
    "fake": LOCAL_RECIPIENT,
}
_ROUTED_COMPANIES = {
    "google": "Google",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "meta-llama": "Meta",
    "meta": "Meta",
    "mistralai": "Mistral",
    "mistral": "Mistral",
    "qwen": "Alibaba Cloud",
    "x-ai": "xAI",
    "xai": "xAI",
    "deepseek": "DeepSeek",
    "moonshotai": "Moonshot AI",
    "z-ai": "Zhipu AI",
    "amazon": "Amazon",
    "microsoft": "Microsoft",
    "cohere": "Cohere",
}
MODES = {"drive": "前台控制", "background": "后台操作"}
send_lock = threading.Lock()
_EMIT_MAX_PENDING = 2048
_EMIT_COND = threading.Condition()
_EMIT_PENDING: deque[tuple[str, str, object]] = deque()
_EMIT_IN_FLIGHT = False
_EMIT_THREAD: threading.Thread | None = None


def _emit_worker():
    global _EMIT_IN_FLIGHT
    while True:
        with _EMIT_COND:
            while not _EMIT_PENDING:
                _EMIT_COND.wait()
            _event, line, stream = _EMIT_PENDING.popleft()
            _EMIT_IN_FLIGHT = True
        try:
            with send_lock:
                print(line, file=stream, flush=True)
        except (OSError, ValueError):
            pass
        finally:
            with _EMIT_COND:
                _EMIT_IN_FLIGHT = False
                if not _EMIT_PENDING:
                    _EMIT_COND.notify_all()


def _ensure_emit_worker_locked():
    global _EMIT_THREAD
    if _EMIT_THREAD is None or not _EMIT_THREAD.is_alive():
        _EMIT_THREAD = threading.Thread(target=_emit_worker, name="stardive-bridge-stdout", daemon=True)
        _EMIT_THREAD.start()


def flush_emit(timeout=5.0):
    """Wait until all queued stdout JSON lines have been flushed before os._exit()."""
    deadline = time.monotonic() + max(0.0, float(timeout))
    with _EMIT_COND:
        while _EMIT_PENDING or _EMIT_IN_FLIGHT:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            _EMIT_COND.wait(remaining)
    return True


class Failure(Exception):
    pass


CLIENT_LOG_MAX_BYTES = 4 * 1024 * 1024
CLIENT_LOG_BACKUPS = 2
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_ERROR_ACCESS_DENIED = 5


def _spawn_breakaway(args, *, base_flags=None, **kwargs):
    """Spawn a third-party user process outside StarDive's ChildJob.

    Falls back to `base_flags` if a nested host Job disallows breakaway
    (`ERROR_ACCESS_DENIED` / WinError 5).
    """
    if base_flags is None:
        base_flags = getattr(sp, "CREATE_NO_WINDOW", 0)
    try:
        return sp.Popen(args, creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB, **kwargs)
    except OSError as exc:
        if getattr(exc, "winerror", None) == _ERROR_ACCESS_DENIED:
            return sp.Popen(args, creationflags=base_flags, **kwargs)
        raise


def _open_external_url(url):
    """Open a browser URL detached from StarDive's ChildJob on Windows."""
    if (
        sys.platform == "win32"
        and isinstance(url, str)
        and url.startswith(("https://", "http://"))
        and not any(ch.isspace() or ch == '"' for ch in url)
    ):
        rundll = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "rundll32.exe")
        try:
            _spawn_breakaway(
                [rundll, "url.dll,FileProtocolHandler", url],
                stdin=sp.DEVNULL,
                stdout=sp.DEVNULL,
                stderr=sp.DEVNULL,
            )
            return True
        except OSError:
            pass
    import webbrowser

    return bool(webbrowser.open(url))


def _rotate_log_file(log_dir, stem, max_bytes, backups):
    log_path = log_dir / f"{stem}.log"
    if log_path.is_file() and not log_path.is_symlink() and log_path.stat().st_size > max_bytes:
        for idx in range(backups, 0, -1):
            dst = log_dir / f"{stem}.{idx}.log"
            src = log_dir / (f"{stem}.log" if idx == 1 else f"{stem}.{idx - 1}.log")
            if src.is_file() and not src.is_symlink():
                dst.unlink(missing_ok=True)
                src.replace(dst)
    return log_path


def _open_service_log():
    try:
        log_dir = Path.home() / ".stardive" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "desktop-service.log"
        try:
            _rotate_log_file(log_dir, "desktop-service", 262_144, 1)
        except OSError:
            pass
        if log_path.is_symlink():
            return None
        return log_path.open("ab")
    except OSError:
        return None


def _open_client_log(max_bytes=CLIENT_LOG_MAX_BYTES, backups=CLIENT_LOG_BACKUPS):
    try:
        log_dir = Path.home() / ".stardive" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "desktop-client.log"
        try:
            _rotate_log_file(log_dir, "desktop-client", max_bytes, backups)
        except OSError:
            pass
        if log_path.is_symlink():
            return None
        return log_path.open("ab")
    except OSError:
        return None


def emit(event, **fields):
    line = json.dumps(dict(event=event, **fields), ensure_ascii=True)
    stream = sys.stdout
    with _EMIT_COND:
        if len(_EMIT_PENDING) >= _EMIT_MAX_PENDING:
            # Drop oldest non-terminal entry so control/result/failure lines never stall the reader.
            dropped = False
            for idx, (ev, _, _) in enumerate(_EMIT_PENDING):
                if ev not in ("result", "failure", "draw"):
                    del _EMIT_PENDING[idx]
                    dropped = True
                    break
            if not dropped:
                _EMIT_PENDING.popleft()
        _EMIT_PENDING.append((event, line, stream))
        _ensure_emit_worker_locked()
        _EMIT_COND.notify()


def confirm(title, text, seconds=60):
    # Default No. Only the native dialog can authorize the operation.
    return u.MessageBoxTimeoutW(None, text, title, 0x40000 | 0x100 | 0x30 | 4, 0, int(seconds * 1000)) == 6


def watch_shutdown():
    # The GUI owns this helper. No recording or consent request outlives it.
    for line in sys.stdin.buffer:
        if json.loads(line).get("stop"):
            break
    os._exit(2)


def read_request():
    """Keep track of stop bytes prefetched along with the first JSON line."""
    stream = sys.stdin.buffer
    body = bytearray()
    while block := stream.peek(1):
        end = block.find(b"\n")
        if end < 0:
            body.extend(stream.read(len(block)))
            continue
        body.extend(stream.read(end + 1))
        req = json.loads(body)
        extra = stream.read(len(block) - end - 1) if req.get("op") == "login" else b""
        return req, extra
    raise EOFError


def _browser_login(extra):
    from freefall import raixis_auth
    from freefall.windows_pipe import lines

    cancel = threading.Event()

    def watch():
        try:
            for line in lines(sys.stdin.buffer, extra):
                msg = json.loads(line)
                if msg.get("cancel_login") or msg.get("stop"):
                    break
        finally:
            cancel.set()

    threading.Thread(target=watch, daemon=True).start()
    try:
        profile = raixis_auth.login_via_browser(cancel=cancel, browser_opener=_open_external_url)
    except (raixis_auth.RaixisAuthError, OSError):
        raise Failure("已取消登录。" if cancel.is_set() else "浏览器登录未完成，请重试。") from None
    return _profile(profile)


def _parse_amount(val) -> float:
    if isinstance(val, bool) or val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val) if math.isfinite(val) else 0.0
    if isinstance(val, str):
        try:
            parsed = float(val.strip())
            return parsed if math.isfinite(parsed) else 0.0
        except ValueError:
            return 0.0
    return 0.0


def _profile(data):
    models = data.get("realtime_models")
    qwen = (
        isinstance(models, list)
        and all(isinstance(model, str) for model in models)
        and "qwen3.8-omni-flash-realtime" in models
    )
    unlock = data.get("onboarding_unlock")
    return dict(
        signed=True,
        funnelKey=_funnel_key(data.get("email"), data.get("user_id")),
        name=data.get("display_name") or data.get("email") or "锐识",
        email=data.get("email") or "",
        realtime=qwen or data.get("realtime_available") is True,
        qwenRealtime=qwen,
        credits=_parse_amount(data.get("credits")),
        debt=_parse_amount(data.get("credit_debt")),
        timedCredits=_parse_amount(data.get("timed_credits")),
        timedCreditsExpiresAt=str(data.get("timed_credits_expires_at") or ""),
        onboardingUnlock=unlock if isinstance(unlock, dict) else None,
    )


def _funnel_key(email, user_id):
    # Bind async work to the account that generated the event. Never persist a raw identifier.
    identity = str(user_id or "").strip() or str(email or "").strip().lower()
    return hashlib.sha256(identity.encode()).hexdigest() if identity else ""


def _report_activation_funnel(req):
    """Run in the native host's dedicated one-shot process, never in the task/stop slot."""
    from freefall import raixis_auth

    stage, mode = req.get("stage"), req.get("mode")
    if not isinstance(stage, str) or stage not in raixis_auth.ACTIVATION_FUNNEL_STAGES:
        raise Failure("无效的激活漏斗阶段。")
    if mode is not None and (not isinstance(mode, str) or mode not in raixis_auth.ACTIVATION_FUNNEL_MODES):
        raise Failure("无效的操作模式。")
    try:
        store = raixis_auth.default_store()
        session = store.load()
        if not session:
            return dict(ok=False)
        key = _funnel_key(session.email, session.user_id)
        if not key or key != req.get("accountKey"):
            return dict(ok=False)
        # One marker per step avoids lost updates from concurrent short-lived processes.
        marker = Path.home() / ".stardive" / "funnel" / key / stage
        if not marker.is_file():
            token = raixis_auth.get_access_token(store=store, use_env_token=False, timeout=5.0)
            current = store.load()
            if (
                not token
                or not current
                or token != current.access_token
                or key != _funnel_key(current.email, current.user_id)
            ):
                return dict(ok=False)
            result = raixis_auth.report_activation_funnel(stage, mode=mode, access_token=token, timeout=5.0)
            if not result["ok"] or result["stage"] != stage:
                return dict(ok=False)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
        return dict(ok=True, stage=stage, reported=True)
    except Exception:
        # A later occurrence may retry. Do not expose service or credential errors to the UI.
        return dict(ok=False)


WHOAMI_TIMEOUT_S = 35


def _whoami():
    from freefall import raixis_auth

    # HTTP timeouts do not bound refresh lock waits or the entire retry sequence.
    deadline = time.monotonic() + WHOAMI_TIMEOUT_S
    profile = None

    def lookup():
        nonlocal profile
        try:
            profile = _profile(raixis_auth.fetch_account(timeout=11.0))
        except raixis_auth.RaixisAuthError as exc:
            if str(exc) == "not signed in to Raixis; run `stardive login`":
                profile = dict(signed=False)
            elif str(exc) == "Raixis session expired; run `stardive login` again":
                profile = dict(signed=False, expired=True)
        except Exception:
            # Never let credential or response details escape via the thread traceback.
            return

    worker = threading.Thread(target=lookup, daemon=True)
    worker.start()
    worker.join(max(0, deadline - time.monotonic()))
    if worker.is_alive() or profile is None:
        raise Failure("未能验证锐识账号，请检查登录状态或网络。")
    return profile


def account(action, extra=b""):
    if action not in ("whoami", "login", "logout"):
        raise Failure("不支持的账号操作")
    if action == "whoami":
        return _whoami()
    if action == "logout" and not confirm("退出锐识", "退出本机锐识账号？"):
        raise Failure("已取消退出")
    if action == "login":
        return _browser_login(extra)
    result = sp.run(
        [*CLI, action, "--json"],
        capture_output=True,
        stdin=sp.DEVNULL,
        timeout=35,
        creationflags=sp.CREATE_NO_WINDOW,
    )
    data = json.loads(result.stdout)
    if result.returncode or data.get("ok") is not True:
        raise Failure("未能验证锐识账号，请检查登录状态或网络。")
    if not data.get("logged_out"):
        raise Failure("退出失败")
    return dict(signed=False)


def allowed_account():
    a = account("whoami")
    if not a["signed"]:
        raise Failure("登录已过期，请重新登录锐识账号。" if a.get("expired") else "请先登录锐识账号")
    if a["debt"] > 0 or a["credits"] <= 0:
        raise Failure("锐识积分不足或存在欠费，请检查账号。")
    return a


RAIXIS_QWEN_LIVE = "raixis-realtime:qwen3.8-omni-flash-realtime"
HOSTED_QWEN_LIVE_MESSAGES = frozenset(
    {
        "锐识实时语音请求无效，请更新客户端或稍后重试。",
        "锐识登录已过期，请重新登录。",
        "锐识积分不足，请充值后恢复监听。",
        "请确认锐识账号已开通千问实时语音。",
        "锐识实时请求过于频繁，请稍后重试。",
        "锐识实时连接过多，请关闭其他监听后重试。",
        "锐识实时语音连接超时，请稍后重试。",
        "锐识实时服务暂不可用，请稍后重试。",
        "锐识实时服务拒绝了请求，请检查模型权限。",
        "锐识实时连接失败，请检查网络和登录状态。",
        "请先登录锐识账号。",
        "当前锐识账号未开通千问实时语音。",
    }
)


def live_route(speech, profile):
    # Mirror AppState.hostedVoice. Only the authenticated account can select
    # hosted A/V, never a model name or a capability supplied by the webview.
    if speech == "raixis-live" and profile.get("signed") and profile.get("realtime") is True:
        return "Raixis-Qwen" if profile.get("qwenRealtime") is True else "Raixis-Realtime"
    return "Raixis-Live"


def text_live_provider(provider, mode, profile):
    """Route typed commands through hosted Qwen Live when the verified account supports it."""
    if provider == "raixis" and mode in ("drive", "background") and profile and profile.get("qwenRealtime") is True:
        return RAIXIS_QWEN_LIVE
    return None


def key_path(provider):
    if provider not in DIRECT and provider != "seed":
        raise Failure("未知密钥类型。")
    path = Path.home() / ".stardive" / f"{provider}_key.bin"
    if path.parent.is_symlink() or path.parent.is_junction() or path.is_symlink():
        raise Failure("密钥目录异常。")
    return path


def saved_key(provider):
    try:
        path = key_path(provider)
        if not path.is_file() or path.stat().st_size > 8192:
            return None
        raw = _windows_session_bytes(path.read_bytes(), protect=False)
        # Do not accept a different DPAPI credential (e.g. a login session).
        if raw.startswith(f"stardive-{provider}-v1\0".encode("ascii")):
            key = raw.split(b"\0", 1)[1].decode("ascii")
            if re.fullmatch(r"[!-~]{1,4096}", key):
                return key
    except (OSError, UnicodeError):
        pass
    return None


def check_key_format(value):
    key = value.strip() if isinstance(value, str) else ""
    if any(mask in key for mask in ("*", "•", "…", "...")):
        raise Failure("密钥包含遮挡符号，请复制完整的 API Key 原文。")
    if (
        not re.fullmatch(r"[!-~]{1,4096}", key)
        or key.lower().startswith(
            (
                "ark_api_key=",
                "deepseek_api_key=",
                "seed_realtime_api_key=",
                "x-api-key:",
                "authorization:",
                "https://",
                "http://",
            )
        )
        or any(c in key for c in ("'", '"', chr(96)))
    ):
        raise Failure("请输入完整的 API Key，不要包含引号、变量名、Bearer 或空格。")
    return key


def check_model_id(provider, raw_model):
    if provider == "ollama":
        model = raw_model.strip() if isinstance(raw_model, str) else ""
        if (
            not isinstance(raw_model, str)
            or not 1 <= len(model) <= 128
            or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*(?::[\w.-]+)?", model, re.ASCII)
            or model.lower().endswith(("-cloud", ":cloud"))
        ):
            raise Failure("请填写本机 Ollama 的视觉模型名称，例如 qwen3-vl:4b-instruct。")
        return model
    if provider not in DIRECT:
        raise Failure("请重新选择模型服务。")
    default_model = DIRECT[provider][1].split(":", 1)[1]
    if raw_model is None or (isinstance(raw_model, str) and not raw_model.strip()):
        if not default_model:
            raise Failure(f"请填写{DIRECT[provider][0]}的模型 ID，例如 gpt-4o-mini。")
        return default_model
    if not isinstance(raw_model, str):
        raise Failure("模型 ID 格式无效。")
    model = raw_model.strip()
    if not 1 <= len(model) <= 128 or not re.fullmatch(r"[A-Za-z0-9._:@/+-]{1,128}", model):
        raise Failure("模型 ID 仅支持字母、数字及 . _ : @ / + -，且不能包含空格或换行。")
    return model


def check_custom_base_url(provider, raw_url):
    if raw_url is None or (isinstance(raw_url, str) and not raw_url.strip()):
        if provider == "openai-compatible":
            raise Failure("请填写自定义（OpenAI 兼容）服务的接口地址（Base URL）。")
        return None
    if not isinstance(raw_url, str):
        raise Failure("接口地址格式无效。")
    url = raw_url.strip()
    if len(url) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise Failure("接口地址包含无效字符或长度超限。")
    try:
        check_base_url(provider, url)
    except ValueError:
        raise Failure("接口地址无效：请使用 https://（本机地址可用 http://），且不要包含用户名或密码。") from None
    if provider in ("openai-compatible", "ollama") and "?" in url:
        return url
    return url.rstrip("/")


def _catalog_url(provider, custom_base_url=None):
    base = custom_base_url
    if not base:
        if provider == "bailian":
            base = BAILIAN_DEFAULT_BASE_URL
        else:
            base = DEFAULT_BASE_URLS.get(provider, "")
    base = base.strip()
    if not base:
        return ""
    # Only the path identifies the endpoint. Gateway query values can also end in slashes.
    parts = urlsplit(base)
    path = parts.path.rstrip("/")
    if path.lower().endswith("/chat/completions"):
        path = path[: -len("/chat/completions")].rstrip("/")
    return parts._replace(path=path + "/models").geturl()


def _catalog_headers(provider, key):
    if not key:
        return {"Accept": "application/json"}
    if provider == "anthropic":
        return {"x-api-key": key, "anthropic-version": "2023-06-01", "Accept": "application/json"}
    if provider == "gemini":
        return {"x-goog-api-key": key, "Accept": "application/json"}
    return {"Authorization": "Bearer " + key, "Accept": "application/json"}


def _parse_catalog_ids(provider, payload):
    if not isinstance(payload, dict):
        raise ValueError
    if provider == "gemini" and isinstance(payload.get("models"), list):
        ids = set()
        for item in payload["models"]:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise ValueError
            ids.add(item["name"].removeprefix("models/").strip())
        return ids
    rows = payload.get("data")
    if rows is None and isinstance(payload.get("Result"), dict):
        rows = payload["Result"].get("Items")
    if not isinstance(rows, list):
        raise ValueError
    ids = set()
    for item in rows:
        if not isinstance(item, dict):
            raise ValueError
        raw_id = item.get("id") if isinstance(item.get("id"), str) else item.get("Id")
        if not isinstance(raw_id, str):
            raise ValueError
        ids.add(raw_id.strip())
    return ids


def check_catalog(provider, key, *, model=None, base_url=None):
    """One explicit metadata request. Never expose raw headers, body or errors."""
    import httpx

    label, default_spec, _ = DIRECT[provider]
    if key is not None and key != "":
        key = check_key_format(key)
    elif provider not in KEY_OPTIONAL_PROVIDERS:
        raise Failure(f"请先保存 {label} API Key。")
    else:
        key = None
    custom_url = check_custom_base_url(provider, base_url)
    catalog_url = _catalog_url(provider, custom_url)
    if not catalog_url:
        raise Failure(f"请先填写 {label} 的接口地址。")
    target_model = (model or "").strip() or default_spec.split(":", 1)[1]
    is_loopback = _is_loopback(urlsplit(catalog_url).hostname)
    try:
        with httpx.Client(trust_env=not is_loopback, follow_redirects=False, timeout=12) as client:
            resp = client.get(catalog_url, headers=_catalog_headers(provider, key))
        status = resp.status_code
        if status != 200:
            code = ""
            try:
                err = resp.json().get("error")
                if isinstance(err, dict) and isinstance(err.get("code"), str):
                    code = err["code"]
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
            return dict(status=status, code=code)
        ids = _parse_catalog_ids(provider, resp.json())
        return dict(status=200, visible=(target_model in ids) if target_model else bool(ids), count=len(ids))
    except httpx.HTTPError:
        raise Failure(f"{label} 模型列表请求未完成，请检查网络连接和接口地址。") from None
    except (ValueError, KeyError, TypeError):
        raise Failure(f"{label} 模型列表格式异常，暂时无法确认模型权限。") from None


def key_settings(req):
    provider, op = req["op"].split("_", 1)
    label = "豆包语音 Seed-Realtime" if provider == "seed" else DIRECT[provider][0]
    if op == "status":
        return dict(saved=bool(saved_key(provider)))
    if op == "verify":
        custom_url = check_custom_base_url(provider, req.get("baseUrl"))
        key = saved_key(provider)
        if not key and provider not in KEY_OPTIONAL_PROVIDERS:
            raise Failure(f"请先保存 {label} API Key。")
        if key:
            check_key_format(key)
        host = urlsplit(custom_url).hostname if custom_url else ""
        dest = f"{label}（{host}）" if host else label
        auth_note = "使用已保存的密钥" if key else "不携带密钥"
        if not confirm("验证连接", f"{auth_note}向 {dest} 查询一次模型列表？不发画面或指令，不调用推理。"):
            raise Failure("已取消验证。")
        return dict(saved=bool(key), **check_catalog(provider, key, model=req.get("model"), base_url=custom_url))
    path = key_path(provider)
    try:
        if op == "remove":
            if not confirm("移除密钥", f"从当前 Windows 用户中移除 StarDive 保存的 {label} API Key？"):
                raise Failure("已取消移除。")
            path.unlink(missing_ok=True)
            return dict(saved=False)
        key = check_key_format(req.get("key"))
        payload = _windows_session_bytes(
            f"stardive-{provider}-v1\0".encode("ascii") + key.encode("ascii"), protect=True
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        # Protect before writing, then atomically replace the previous key.
        with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as tmp:
            tmp.write(payload)
            tmp.close()
            os.replace(tmp.name, path)
        return dict(saved=True)
    except OSError:
        raise Failure("无法更新本机加密密钥，请检查 Windows 用户权限。") from None


def task_base_url(provider, req):
    if provider == "raixis" or is_official_build():
        return None
    return check_custom_base_url(provider, req.get("baseUrl"))


def task_service(provider, req):
    """Select the disclosed task destination. No key comes from the task request."""
    if provider == "raixis":
        if not is_official_build():
            raise Failure("开源自编译版仅支持自有密钥或本地模型，不提供锐识账号接入。")
        return RAIXIS_SEED, "星图锐识", "由星图锐识处理", {}
    if is_official_build():
        raise Failure("官方版仅支持锐识账号接入，请先登录锐识账号。")
    if provider == "ollama":
        raw_model = req.get("model") if req.get("model") not in (None, "") else req.get("ollamaModel")
        model = check_model_id("ollama", raw_model)
        base_url = check_custom_base_url("ollama", req.get("baseUrl"))
        host = urlsplit(base_url).hostname if base_url else None
        if host and not _is_loopback(host):
            return f"ollama:{model}", f"Ollama（{host}）", f"由 {host} 上的 Ollama 服务处理", {}
        return f"ollama:{model}", "本机 Ollama", "由本机 Ollama 服务处理", {}
    if isinstance(provider, str) and provider in DIRECT:
        label, _, key_env = DIRECT[provider]
        model = check_model_id(provider, req.get("model"))
        base_url = check_custom_base_url(provider, req.get("baseUrl"))
        key = saved_key(provider)
        if not key and provider not in KEY_OPTIONAL_PROVIDERS:
            raise Failure(f"请先在「模型与语音」保存 {label} API Key。")
        keys_env = {key_env: check_key_format(key)} if key else {}
        host = urlsplit(base_url).hostname if base_url else None
        display_label = f"{label}（{host}）" if host else label
        cost = (
            f"由 {host} 上的自定义兼容服务处理"
            if provider == "openai-compatible" and host
            else f"由{display_label}计费"
        )
        return f"{provider}:{model}", display_label, cost, keys_env
    raise Failure("请重新选择模型服务。")


def problem(message, provider="raixis"):
    if provider == "ollama":
        return "请检查 Ollama 服务是否已启动、接口地址是否正确，以及所选模型是否支持看图。"
    stripped = message.strip()
    if provider == "raixis" and stripped in HOSTED_QWEN_LIVE_MESSAGES:
        return stripped
    for notice in (
        "锐识实时语音请求无效",
        "锐识登录已过期，请重新登录",
        "锐识积分不足，请充值后恢复监听",
        "锐识实时语音未开通",
        "锐识实时语音连接过多",
        "锐识实时语音服务拒绝了请求",
        "请检查锐识账号登录和实时语音权限",
        "请先登录锐识账号",
    ):
        if notice in message:
            return notice
    if provider == "deepseek":
        match = re.search(r"\bHTTP (\d{3})\b", message)
        status = match[1] if match else ""
        return {
            "401": "DeepSeek 鉴权失败（401），请在「模型与语音」验证密钥。",
            "402": "DeepSeek 余额不足（402），请检查账号余额。",
            "403": "DeepSeek 拒绝访问（403），请检查账号权限。",
            "404": "DeepSeek 模型或接口不存在（404），请检查模型 ID 和接口地址。",
            "429": "DeepSeek 请求受限（429），请稍后重试。",
        }.get(status, "DeepSeek 请求未完成，请检查网络、接口地址和模型权限。")
    if provider == "ark":
        if re.search(r"\bArk HTTP 401\b", message):
            return "方舟鉴权失败（401）。请在「模型与语音」验证密钥。"
        if re.search(r"\bArk HTTP 404\b", message):
            return "方舟请求失败（404）。请在「模型与语音」核对模型或推理接入点 ID、接口地址和账号权限。"
        if re.search(r"\bArk HTTP 403\b", message):
            return "请检查方舟模型或推理接入点是否可用，以及账号的模型权限。"
        return "方舟请求未完成，请检查网络、接口地址和模型服务。"
    if provider in DIRECT:
        label = DIRECT[provider][0]
        match = re.search(r"\bHTTP (\d{3})\b", message)
        status = match[1] if match else ""
        return {
            "401": f"{label} 鉴权失败（401），请在「模型与语音」核对 API Key。",
            "402": f"{label} 余额不足（402），请检查账号额度。",
            "403": f"{label} 拒绝访问（403），请检查账号或模型权限。",
            "404": f"{label} 模型或接口不存在（404），请检查模型 ID 和接口地址。",
            "429": f"{label} 请求受限（429），请稍后重试。",
        }.get(status, f"{label} 请求未完成，请检查网络、接口地址、模型 ID 和权限。")
    if "upstream HTTP 401" in message:
        trace = re.search(r"Raixis HTTP 502 \(upstream HTTP 401\) trace=([0-9a-fA-F]{32})\Z", message)
        detail = f"请向服务方提供追踪号 {trace[1]}" if trace else "请联系服务方检查上游授权。"
        return "锐识上游模型授权失败（502 / 401）。" + detail
    if "502" in message:
        return "锐识模型服务暂不可用（502）。"
    if "401" in message:
        return "请重新验证锐识登录状态。"
    if "402" in message or "积分" in message:
        return "请检查锐识积分余额。"
    return "模型请求未完成，请检查网络和服务状态。"


REFUSAL_DETAILS = {
    "hit": "点击位置在共享范围外，或被其他窗口遮挡。已停止，请核对目标。",
    "landing": "实际光标偏离目标，已阻止按下。请核对已执行的步骤。",
    "changed": "落点处的窗口已变化，已阻止按下。请核对已执行的步骤。",
    "keys": "目标未取得前台焦点，按键未发送。",
    "typing": "输入时窗口发生切换，已停止。请检查已输入的内容。",
    "interrupted": "检测到接管或窗口变化，已停止操作。",
    "element_disabled": "目标控件当前不可用，已停止操作。",
}


def live_problem(code, message, refusal=None):
    """The desktop may refuse an action after a valid response from the gateway."""
    if code == "audio" and message in ("本机处理积压，已停止通话。", "本地语音过滤异常，已停止通话。"):
        return message
    if refusal in REFUSAL_DETAILS:
        return REFUSAL_DETAILS[refusal]
    if refusal in ("no_frame_mapping", "stale_target", "frame_changed"):
        return "画面已变化，未执行该步。请核对当前画面，已执行的步骤不会自动撤销。"
    if refusal == "ambiguous_app":
        return "找到多个目标窗口，未能确定应打开哪一个。"
    if refusal == "open_not_found":
        return "在已安装的应用中找不到指定名称，未打开目标。"
    if refusal == "unsupported_app":
        return "Windows 启动器不支持这个目标，未执行打开操作。"
    if refusal == "open_failed":
        return "Windows 未能启动目标应用。"
    if refusal == "open_needs_location":
        return "未能定位目标应用的窗口，没有发送输入。"
    if refusal in (
        "off_target_app",
        "off_target_window",
        "no_target_app",
        "app_not_foreground_on_display",
        "focus_unverified",
    ):
        return "目标窗口未在所选范围内或不在前台，该步已停止。"
    if refusal:
        return "本机未能执行这一步，请核对目标窗口及操作权限。"
    if message.startswith("Model call failed"):
        if "Raixis model stream failed" in message or "did not return a complete response" in message:
            return "模型响应中断，请核对已执行的步骤。"
        if "transport failed" in message:
            return "模型连接中断，请核对网络和当前画面。"
    if message.startswith("Waiting for a fresh screen"):
        return "尚未收到新画面，请核对共享窗口后再说。"
    if message.startswith("Doubao Live skipped a long recording"):
        return "语音过长，请分成短句。"
    if "Raixis HTTP" in message or "upstream HTTP" in message or "积分" in message:
        status = re.search(r"Raixis HTTP (\d{3})", message)
        if status and status[1] not in ("401", "402", "502"):
            return f"锐识网关请求失败（HTTP {status[1]}）。"
        return problem(message)
    if code == "voice_task" and message in (
        "当前任务还在进行，请说明要补充还是改做其他任务。",
        "上一步的操作结果还不确定，请先确认画面。",
        "当前任务已变化，请重新说明需求。",
    ):
        return message
    if code == "max_turns":
        return max_turns_notice(message)
    return {
        "voice_task": "本次语音指令未提交，请核对当前任务。",
        "instant": "快捷操作未得到执行确认，请核对目标窗口。",
        "stopped": "本轮操作已停止，请核对已执行的步骤。",
        "unverified": "未能确认任务完成，请核对当前画面。",
        "max_turns": "已达到操作步骤上限，请核对当前画面。",
        "stuck": "未观察到任务进展，已停止。",
        "timeout": "本轮等待超时，请核对当前结果。",
        "audio": "本句语音处理未完成，请稍后重试。",
        "provider": "模型服务未返回有效结果。",
        "agent_acting": "另一个任务正在操作电脑，本次指令未执行。",
        "acting_lock": "无法取得本机操作锁，本次指令未执行。",
        "error": "任务执行出错，请核对已执行的步骤。",
    }.get(code, "本句处理未完成，无法确定失败原因。")


def first_key_refused(phases):
    # Only a rejected *first* key batch is safe to re-plan. Never replay an
    # accepted action, a click, an uncertain submission or a stopped session.
    inputs = [
        p
        for p in phases
        if p in ("press", "click", "type", "scroll", "move", "drag", "step") or p.startswith(("refused_", "ack_"))
    ]
    return (
        inputs == ["press", "refused_off_target_window"]
        and phases.count("refused") == 1
        and phases[-1:] == ["task_stopped"]
        and not set(phases).intersection({"accepted", "manual", "pipe", "escape", "monitor", "approved", "denied"})
    )


def task_args(mode, app, text, *, island=False):
    if mode not in MODES or not text.strip() or len(text) > 2000 or "\0" in text:
        raise Failure("请检查操作模式和指令。")
    if app:
        raise Failure("仅支持共享一个屏幕，请重新选择共享范围。")
    if island and any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in text):
        raise Failure("请使用单行指令。")
    if not island and mode == "drive":
        raise Failure("请从小岛提交前台指令。")
    args = []
    if island:
        args.append("--island-task")
    elif mode == "background":
        args.append("--desktop-background")
    cli_mode = "drive" if (island or mode == "background") else mode
    return args + ["--mode", cli_mode, "--seconds", "150", "--yes"] + ([] if island else ["--text", text])


def scope(req):
    if req.get("scope") != "screen":
        raise Failure("仅支持共享一个屏幕，请重新选择共享范围。")
    raw_target = req.get("target")
    key = "pointer" if raw_target is None else raw_target
    all_screens = screens()
    for item in all_screens:
        if item["pointer"] if key == "pointer" else item["key"] == key:
            return None, "共享一个屏幕（" + item["label"] + "）", {"STARDIVE_DISPLAY": item["key"]}
    if key == "pointer" and all_screens:
        item = all_screens[0]
        return None, "共享一个屏幕（" + item["label"] + "）", {"STARDIVE_DISPLAY": item["key"]}
    raise Failure("请重新选择共享范围。")


_COMPANY_NAMES = {
    "ark": "Volcengine Ark (Doubao)",
    "raixis": "Raixis",
    "deepseek": "DeepSeek",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "gemini": "Google",
    "openrouter": "OpenRouter",
    "bailian": "Alibaba Cloud",
}
_DEFAULT_HOSTS = {
    "ark": "ark.cn-beijing.volces.com",
    "deepseek": "api.deepseek.com",
    "openai": "api.openai.com",
    "anthropic": "api.anthropic.com",
    "gemini": "generativelanguage.googleapis.com",
    "openrouter": "openrouter.ai",
    "bailian": "maas.qianwenaiapi.com",
}


def _url_host(url):
    if not isinstance(url, str) or not url.strip():
        return None
    rest = url.strip().split("://", 1)[-1]
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    authority = authority.rsplit("@", 1)[-1]
    if authority.startswith("["):
        return authority[1:].split("]", 1)[0] or None
    return authority.split(":", 1)[0] or None


def _custom_gateway_host(provider, base_url):
    default = _DEFAULT_HOSTS.get(provider)
    if not default or not base_url:
        return None
    host = _url_host(base_url)
    if not host:
        return None
    lower = host.lower()
    if provider == "bailian" and (
        lower == "maas.qianwenaiapi.com"
        or lower == "dashscope.aliyuncs.com"
        or lower.endswith(".dashscope.aliyuncs.com")
    ):
        return None
    if lower == default:
        return None
    return host


def expected_recipient(provider="raixis", *, spec=None, base_url=None):
    if provider == "ollama":
        host = _url_host(base_url)
        if host and not _is_loopback(host):
            return f"hosted services the brain sends screen, text or audio to: the Ollama server at {host} (planner)"
        return LOCAL_RECIPIENT
    if provider == "openai-compatible":
        host = _url_host(base_url)
        if not host:
            return None
        if _is_loopback(host):
            return LOCAL_RECIPIENT
        return f"hosted services the brain sends screen, text or audio to: the OpenAI-compatible server at {host} (planner)"
    company = _COMPANY_NAMES.get(provider)
    if not company:
        return None
    model = spec.split(":", 1)[1].strip() if isinstance(spec, str) and ":" in spec else ""
    routed = None
    if "/" in model:
        candidate = _ROUTED_COMPANIES.get(model.split("/", 1)[0].lower())
        if candidate and candidate != company:
            routed = candidate
    gateway = _custom_gateway_host(provider, base_url)
    if routed and gateway:
        return (
            f"hosted services the brain sends screen, text or audio to: {company} ({routed} model, {gateway}) (planner)"
        )
    if routed:
        return f"hosted services the brain sends screen, text or audio to: {company} ({routed} model) (planner)"
    if gateway:
        return f"hosted services the brain sends screen, text or audio to: {company} ({gateway}) (planner)"
    return f"hosted services the brain sends screen, text or audio to: {company} (planner)"


def verified(probe, provider="raixis", *, spec=None, base_url=None):
    expected = expected_recipient(provider, spec=spec, base_url=base_url)
    return (
        expected is not None
        and "brain verified: it is the brain this launch started" in probe.splitlines()
        and "connected, no screen sent" in probe
        and [line for line in probe.splitlines() if line.startswith("hosted services")] == [expected]
    )


REASONS = {
    "escape": "已连续按两次 Esc 停止。",
    "monitor": "键鼠安全监控不可用，已停止控制。",
    "pipe": "控制通道已断开，已停止控制。",
    "timeout": "任务超时，操作结果待核对。",
    "denied": "未授权本次共享，未发送画面。",
    "declined": "本次操作选择了否，已停止。",
    "approval_timeout": "操作确认已超时，该步未执行。请先核对当前结果。",
    "approval_error": "无法读取确认结果，该步未执行。",
    "approval_stale": "确认后无法核实原目标，已停止，不会自动重试。请核对已执行的步骤。",
    "capture": "无法继续捕获所选范围，请检查窗口、显示器和权限。",
    "target": "目标应用已变化，请重新选择。",
    "connection": "本机执行连接中断，操作结果待核对。",
    "task_stopped": "规划器停止了任务，操作结果待核对。",
    "unverified": "未能从新画面确认结果，请先核对，避免重复执行。",
    "stuck": "画面没有预期变化，已停止重试。",
    "max_turns": "已达到操作步数上限，请核对结果。",
    "refused": "操作被拒绝，未确认最终效果。",
}

MAX_TURNS_RE = re.compile(r"\bStopped after (\d+) turns?\b(?:\s*\(extended (\d+)\))?", re.I)


def max_turns_notice(message):
    match = MAX_TURNS_RE.search(message or "")
    if not match:
        return REASONS["max_turns"]
    turns = int(match.group(1))
    extended = int(match.group(2)) if match.group(2) else 0
    if extended > 0:
        return f"已执行 {turns} 步（已自动延长 {extended} 步），仍未完成，请核对当前画面。"
    return f"已执行 {turns} 步，达到当前步数上限，请核对当前画面。"


def terminal(output, code):
    # Only the native client's machine channel is read. Never parse say/log/stderr.
    lines = output.splitlines()
    states = [s[12:] for s in lines if s.startswith("SD terminal ")]
    if "SD stop monitor" in lines:
        return "monitor"
    if "SD stop pipe" in lines:
        return "pipe"
    if not states and code:
        return next(
            (s[9:] for s in lines if s in ("SD error capture", "SD error monitor", "SD error target")), "connection"
        )
    if len(states) != 1:
        return "connection"
    state = states[0]
    if state != "done":
        return state if state in REASONS else "connection"
    if code or lines.count("SD verified") != 1:
        return "connection"
    results = [s for s in lines if s in ("SD accepted", "SD refused")]
    return "refused" if results and results[-1] == "SD refused" else "done"


def _clean_options(raw):
    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = " ".join(item.split()).strip()
        if not cleaned or len(cleaned) > 64:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
        if len(out) >= 4:
            break
    return out


def local_model(req):
    from freefall.audio import windows_asr as asr

    spec = req.get("asrModel", asr.DEFAULT)
    if spec != asr.DEFAULT:
        if spec not in (asr.SMALL, asr.LARGE):
            raise Failure("请选择支持的本机语音模型。")
        if not asr.installed(spec):
            raise Failure("请先在「模型与语音 → 语音」下载所选千问模型。")
    return spec


def run(req, extra=b""):
    op = req["op"]
    if op == "recharge":
        if not is_official_build():
            raise Failure("开源自编译版仅支持自有密钥或本地模型，不提供锐识账号服务。")
        from freefall import raixis_auth

        # Do not accept a URL from the WebView. Request a short-lived single-use
        # handoff URL from Raixis (with silent fallback to the standard recharge page)
        # and enforce the HTTPS Raixis host restriction before opening the browser.
        url = raixis_auth.request_recharge_url()
        if not isinstance(url, str) or not re.fullmatch(
            r"https://(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*raixis\.com(?:\:443)?(?:/[^\s\\]*)?", url, re.I | re.ASCII
        ):
            url = "https://www.raixis.com/recharge?tab=credits&from=stardive"
        if not _open_external_url(url):
            raise Failure("无法打开锐识充值页面，请检查默认浏览器。")
        return {}
    if op == "asr_model":
        if is_official_build():
            raise Failure("官方发行版不提供本机离线语音模型。")
        from freefall.audio import windows_asr as asr

        spec = req.get("asrModel")
        last = -1

        def progress(done, total):
            nonlocal last
            percent = min(99, done * 100 // total)
            if percent != last:
                emit("asr_progress", model=spec, percent=percent)
                last = percent

        try:
            action = req.get("action")
            if action == "install":
                asr.install(spec, progress)
            elif action == "remove":
                import shutil

                target_dir = asr.folder(spec)
                if target_dir.exists():
                    shutil.rmtree(target_dir)
            elif action != "status":
                raise Failure("未知语音模型操作。")
            return dict(installed=asr.installed(spec))
        except asr.ModelError as exc:
            raise Failure(str(exc)) from None
        except OSError:
            raise Failure("模型文件读写失败，请检查磁盘空间和文件权限。") from None
    if op == "speaker":
        try:
            action = req.get("action")
            uid = _mic_uid(req)
            if action == "enroll":
                audio = req.get("pcm")
                if not isinstance(audio, str) or len(audio) > 960000:
                    raise ValueError
                pcm_bytes = base64.b64decode(audio, validate=True)
                _enroll_voice_profile(pcm_bytes, enabled=True, mic_uid=uid)
            elif action == "remove":
                _delete_voice_profile(mic_uid=uid)
            elif action != "read":
                raise ValueError
            return dict(saved=_voice_profile_status(mic_uid=uid)["enrolled"])
        except Failure:
            raise
        except (OSError, ValueError, RuntimeError):
            raise Failure("声纹操作失败。录入时请单独连续说话至少 4 秒，并检查本机模型。") from None
    if op == "mic_profile":
        return _mic_profile(req)
    if op == "voice_profile":
        try:
            action = req.get("action")
            uid = _mic_uid(req)
            raw = req.get("pcm", "")
            if not isinstance(raw, str) or len(raw) > 960000:
                raise Failure("声纹录音长度无效。")
            pcm_bytes = base64.b64decode(raw, validate=True) if raw else b""
            if action == "status":
                return dict(_voice_profile_status(mic_uid=uid), modelReady=_windows_voice_models_ready())
            if action == "prepare":
                _ensure_windows_voice_models()
                return dict(_voice_profile_status(mic_uid=uid), modelReady=True)
            if action == "enroll":
                enabled = True if req.get("enabled") is None else bool(req.get("enabled"))
                return _enroll_voice_profile(pcm_bytes, enabled=enabled, mic_uid=uid)
            if action == "toggle":
                return _toggle_voice_profile(bool(req.get("enabled")), mic_uid=uid)
            if action == "delete":
                return _delete_voice_profile(mic_uid=uid)
            raise Failure("未知声纹操作。")
        except Failure:
            raise
        except Exception:
            raise Failure("无法准备本地声纹，请检查网络、模型及本机存储权限。") from None
    if op in KEY_OPS:
        if is_official_build() or op.startswith("seed_"):
            raise Failure("当前版本不支持此 API 密钥。")
        return key_settings(req)
    if op == "notes":
        if is_official_build():
            raise Failure("官方发行版不支持应用备注。")
        from freefall.app_notes import AppNotes
        from freefall.server.windows_memory import clean

        notes = AppNotes.in_data_dir(Path.home() / ".stardive")
        action, name, text, index = req.get("action"), req.get("app"), req.get("text"), req.get("index")
        try:
            current = apps()
            valid_names = (
                {a.get("exec") or a["label"] for a in current}
                | {a["label"] for a in current}
                | {a.get("display_name") or a["label"] for a in current}
            )
            if action == "add" and name in valid_names and isinstance(text, str) and clean(text) == text.strip():
                notes.add(name, text)
            elif action == "update" and isinstance(name, str) and isinstance(text, str) and clean(text) == text.strip():
                notes.update_line(name, index, text)
            elif action == "remove_line" and isinstance(name, str):
                notes.remove_line(name, index)
            elif action == "remove":
                notes.remove(name)
            elif action != "read":
                raise ValueError
            return dict(notes=notes.all(), choices=[a.get("display_name") or a["label"] for a in current])
        except (OSError, ValueError):
            raise Failure("请检查应用是否仍在运行，备注需为单行且不含敏感信息，每个应用最多 5 条。") from None
    if op == "memory":
        from freefall.server import windows_memory

        allowed = getattr(windows_memory, "ALLOWED_PROVIDERS", ("raixis", "ark"))
        provider = req.get("provider", "raixis")
        if provider != "raixis" and is_official_build():
            raise Failure("官方版仅支持锐识账号服务。")
        if provider == "raixis" and not is_official_build():
            raise Failure("开源自编译版仅支持自有密钥或本地模型，不提供锐识账号服务。")
        if provider not in allowed:
            raise Failure("当前模型服务没有本机记忆。")
        read = req.get("action") == "read"
        store = None
        try:
            store = windows_memory.Memory(provider, recover=read, load=read)
            return store.snapshot() if read else store.update(req)
        except (OSError, ValueError, RecursionError) as exc:
            if store is None or not store.loaded:
                if isinstance(exc, PermissionError):
                    raise Failure("没有权限访问本机记忆，请检查存储权限。") from None
                raise Failure("本机记忆读取或解密失败，已保留原文件。") from None
            if isinstance(exc, ValueError):
                raise Failure("记忆内容无效、包含敏感信息或已有变动，请刷新后重试。") from None
            raise Failure("本机记忆保存失败，请检查存储权限后重试。") from None
    if op == "version_info":
        from freefall import __version__, hotfix

        st = hotfix.runtime_status(brain_dir=ROOT / "brain")
        shell = st["bundled_version"] or __version__
        return dict(
            version=shell,
            bundled_version=shell,
            patch_version=None,
            patch_healthy=False,
        )
    if op == "update_check":
        from freefall import __version__, hotfix, update

        st = hotfix.runtime_status(brain_dir=ROOT / "brain")
        shell = st["bundled_version"] or __version__
        try:
            out = update._pick_combined_update(
                shell,
                "windows-x64",
                shell_version=shell,
                deps_sha256=st["deps_sha256"],
                patch_root=None,
                windows_desktop=True,
            )
        except update.UpdateError as exc:
            raise Failure(f"检查更新失败：{exc}") from None
        asset = out.get("asset") or {}
        return dict(
            status=out.get("status", "error"),
            kind=out.get("kind", "installer"),
            current=out.get("current", shell),
            version=out.get("version"),
            size=asset.get("size"),
            source=out.get("source"),
            notes_url=out.get("notes_url"),
            releases_url=out.get("releases_url"),
            message=out.get("message") or "",
        )
    if op == "update_apply":
        raise Failure("Windows 桌面版请通过完整安装包更新，请先点击「检查更新」下载新版安装包。")
    if op == "update_download":
        return download_windows_installer(req)
    if op == "history":
        return handle_history(req)
    if op == "diagnostic_report":
        return build_diagnostic_report(req)
    if op == "funnel":
        if not is_official_build():
            raise Failure("开源自编译版仅支持自有密钥或本地模型，不提供锐识账号服务。")
        return _report_activation_funnel(req)
    if op == "feedback_qr":
        return fetch_feedback_qr(req)
    if op == "feedback_submit":
        if not is_official_build():
            raise Failure("开源自编译版请前往 GitHub 提交反馈。")
        if req.get("imagePaths"):
            raise Failure("不支持从页面直接指定本机文件路径。")
        from freefall import raixis_auth

        raw_cat = str(req.get("category") or "functional").strip().lower()
        cat = "data" if raw_cat == "quality" else raw_cat
        actual_raw = req.get("actualResult")
        actual_text = actual_raw.strip() if isinstance(actual_raw, str) else ""
        if actual_text:
            actual_result = compact_diagnostic_report(actual_text, max_chars=1900)
        elif req.get("includeDiagnostics"):
            diag = build_diagnostic_report(req).get("report") or ""
            actual_result = compact_diagnostic_report(diag, max_chars=1900) if diag.strip() else None
        else:
            actual_result = None
        try:
            return raixis_auth.submit_feedback(
                category=cat,
                title=str(req.get("title") or ""),
                description=str(req.get("description") or ""),
                email=str(req.get("email") or ""),
                reproduction_steps=req.get("reproductionSteps"),
                expected_result=req.get("expectedResult"),
                actual_result=actual_result,
                page_url=req.get("pageUrl"),
                user_agent=req.get("userAgent"),
                image_paths=(),
                locale=str(req.get("locale") or "zh"),
                use_env_token=False,
            )
        except raixis_auth.RaixisFeedbackValidationError as exc:
            raise Failure(str(exc)) from None
        except raixis_auth.RaixisAuthError as exc:
            if exc.status_code in (401, 403):
                raise Failure("请先登录锐识账号后再提交反馈。") from None
            raise Failure(f"反馈提交失败：{exc}") from None
    if op == "screens":
        return screens()
    if op == "apps":
        return apps()
    if not is_official_build():
        raise Failure("开源自编译版仅支持自有密钥或本地模型，不提供锐识账号服务。")
    return account(op, extra)


WINDOWS_INSTALLER_NAME = "StarDive-windows-x64.exe"
WINDOWS_PUBLISHER = "Beijing Starixs Technology Co., Ltd"
HISTORY_LIMIT = 200


def _history_path():
    return Path.home() / ".stardive" / "task-history.json"


def _history_entry(item):
    if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not isinstance(item.get("title"), str):
        raise ValueError("invalid history entry")
    timestamp = item.get("startedAt", 0)
    if type(timestamp) is not int or not 0 <= timestamp < 2**64:
        raise ValueError("invalid history timestamp")
    return item


def _load_history(raw):
    if raw is None:
        return []
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, list):
        raise ValueError("invalid history")
    return [_history_entry(item) for item in data]


def _save_history(entries, expected=None):
    from freefall.server import windows_storage as storage

    storage.replace(
        _history_path(), json.dumps(entries[:HISTORY_LIMIT], ensure_ascii=False, indent=2).encode(), expected
    )


def _pending_history(directory):
    # Old random names have no ordering information. Replay those first.
    legacy, ordered = [], []
    for file in directory.iterdir():
        if file.name.startswith(".task-pending-") and file.suffix == ".json":
            (ordered if file.name.startswith(".task-pending-v2-") else legacy).append(file)
    return sorted(legacy, key=lambda p: p.name) + sorted(ordered, key=lambda p: p.name)


def _stage_history(entry):
    from freefall.server import windows_storage as storage

    directory = _history_path().parent
    storage.prepare(directory)
    files = _pending_history(directory)
    seq = 1
    if files and files[-1].name.startswith(".task-pending-v2-"):
        seq += int(files[-1].name.split("-")[3])
    pending = directory / f".task-pending-v2-{seq:020}-{entry['id']}.json"
    storage.replace(pending, json.dumps(entry, ensure_ascii=False).encode())


def _history_transaction(action, new=None):
    from freefall.server import windows_storage as storage

    path = _history_path()
    with storage.locked(path) as snapshot:
        items = _load_history(snapshot)
        files = _pending_history(path.parent)
        if action == "clear":
            if files:
                raise Failure("有待恢复的任务记录，请先刷新，核对后再清空。")
            _save_history([], snapshot)
            return []
        by_id = {item["id"]: item for item in items}
        additions = []
        pending = []
        for file in files:
            raw = storage.read_existing(file)
            if raw is None:
                raise OSError("missing pending history")
            item = _history_entry(json.loads(raw.decode("utf-8")))
            # Use a stable alternate id if the payload differs. A crash after
            # commit but before cleanup must not insert the same delta twice.
            alternate = f"{item['id']}~{file.stem}"
            if alternate in by_id or (item["id"] in by_id and by_id[item["id"]] != item):
                item["id"] = alternate
            if item["id"] not in by_id:
                additions.append(item)
                by_id[item["id"]] = item
            elif by_id[item["id"]] != item:
                raise ValueError("conflicting recovered history")
            pending.append((file, raw))
        if new is not None:
            additions.append(new)
        if additions:
            # The file itself is newest-first. Wall time is for display only.
            items = (additions[::-1] + items)[:HISTORY_LIMIT]
            _save_history(items, snapshot)
        for file, raw in pending:
            if storage.read_existing(file) == raw:
                file.unlink()
        return items


def record_history_entry(req, *, status, result, started):
    import uuid

    from freefall.redact import redact

    title = redact(str(req.get("text") or "").strip())[:200]
    if not title:
        return
    entry = dict(
        id=uuid.uuid4().hex,
        title=title,
        status=status,
        mode=str(req.get("mode") or "drive"),
        provider=str(req.get("provider") or "raixis"),
        scope=str(req.get("label") or req.get("scope") or ""),
        result=redact(str(result or "").strip())[:600],
        startedAt=int(started * 1000),
        durationMs=max(0, int((time.time() - started) * 1000)),
    )
    try:
        _history_transaction("append", entry)
    except (OSError, ValueError, RecursionError):
        # This bridge exits after each task. Preserve only the delta for retry.
        try:
            _stage_history(entry)
        except (OSError, ValueError):
            emit("status", text="任务记录未保存，请检查存储权限。")
        else:
            emit("status", text="任务记录已暂存，恢复访问后请刷新任务记录。")


def handle_history(req):
    action = req.get("action") or "list"
    if action not in ("list", "clear"):
        raise Failure("不支持的任务记录操作。")
    try:
        return dict(items=_history_transaction(action))
    except PermissionError:
        raise Failure("没有权限访问任务记录，请检查本机存储权限后刷新。") from None
    except TimeoutError:
        raise Failure("任务记录正在使用中，请稍后刷新。") from None
    except (ValueError, RecursionError):
        raise Failure("任务记录格式异常，已保留原文件。") from None
    except OSError:
        raise Failure("任务记录读写失败，请稍后刷新。") from None


def _verify_windows_installer(file_path, expected_version):
    script = (
        "$ErrorActionPreference='Stop';"
        "$s=Get-AuthenticodeSignature -LiteralPath $env:STARDIVE_INSTALLER;"
        "if($s.Status -ne 'Valid' -or !$s.TimeStamperCertificate -or "
        "$s.SignerCertificate.GetNameInfo('SimpleName',$false) -cne 'Beijing Starixs Technology Co., Ltd'){exit 1};"
        "if((Get-Item -LiteralPath $env:STARDIVE_INSTALLER).VersionInfo.FileVersion -ne ($env:STARDIVE_VERSION + '.0')){exit 2};"
        "exit 0"
    )
    ps_exe = (
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    env = {
        **os.environ,
        "STARDIVE_INSTALLER": str(file_path),
        "STARDIVE_VERSION": expected_version,
    }
    proc = sp.run(
        [str(ps_exe), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
        env=env,
        capture_output=True,
        timeout=60,
        creationflags=getattr(sp, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        raise Failure("安装包数字签名或版本号校验未通过，已自动删除。")


def download_windows_installer(req):
    from freefall import __version__, hotfix, update

    st = hotfix.runtime_status(brain_dir=ROOT / "brain")
    current = st["bundled_version"] or __version__
    cur4 = hotfix.parse_version4(current)
    base_current_3 = f"{cur4[0]}.{cur4[1]}.{cur4[2]}"
    expected = str(req.get("version") or "").strip()
    if expected and not re.fullmatch(r"\d+\.\d+\.\d+", expected):
        raise Failure("无效的目标版本号。")

    desktop_feeds = [
        update.Feed.starixs_mirror(update.OFFICIAL_OSS_BASE + "/windows"),
        update.Feed.starixs_mirror(update.OFFICIAL_MIRROR_BASE + "/windows"),
    ]
    checked = None
    active_feed = None
    last_err = None
    for idx, feed in enumerate(desktop_feeds):
        try:
            checked = update.check(base_current_3, "windows-x64", feed=feed)
            active_feed = feed
            break
        except update.UpdateError as exc:
            if not exc.recoverable or idx == len(desktop_feeds) - 1:
                raise Failure(f"检查安装包失败：{exc}") from None
            last_err = exc
    if checked is None or active_feed is None:
        raise Failure(f"检查安装包失败：{last_err or '无法连接更新服务'}")
    if checked.get("status") != "available":
        raise Failure("当前已是最新版本，无需下载安装包。")
    asset = checked.get("asset") or {}
    version = str(checked.get("version") or "")
    if asset.get("name") != WINDOWS_INSTALLER_NAME or asset.get("publisher") != WINDOWS_PUBLISHER:
        raise Failure("更新清单中的安装包名称或发布者不受信任，已取消下载。")
    if expected and version != expected:
        raise Failure(f"线上最新版本已更新为 {version}，请重新检查更新后再下载。")

    out_dir = Path.home() / ".stardive" / "updates" / version
    out_dir.mkdir(parents=True, exist_ok=True)
    last_pct = [-1]

    def on_progress(got, total):
        pct = int(got * 100 // max(total, 1))
        if pct != last_pct[0]:
            last_pct[0] = pct
            emit("update_progress", got=int(got), total=int(total), percent=pct, version=version)

    try:
        saved = update.download(base_current_3, out_dir, "windows-x64", feed=active_feed, progress=on_progress)
    except update.UpdateError as exc:
        raise Failure(f"下载安装包失败：{exc}") from None
    saved_asset = saved.get("asset") or {}
    final_path = Path(saved.get("path") or "")
    if (
        saved.get("version") != version
        or saved_asset.get("name") != WINDOWS_INSTALLER_NAME
        or saved_asset.get("publisher") != WINDOWS_PUBLISHER
        or final_path.resolve() != (out_dir / WINDOWS_INSTALLER_NAME).resolve()
    ):
        final_path.unlink(missing_ok=True)
        raise Failure("下载完成后文件校验不匹配，已删除。")
    try:
        _verify_windows_installer(final_path, version)
    except Exception:
        final_path.unlink(missing_ok=True)
        raise
    receipt = dict(
        version=version,
        name=WINDOWS_INSTALLER_NAME,
        sha256=saved_asset.get("sha256"),
        size=saved_asset.get("size"),
        publisher=WINDOWS_PUBLISHER,
    )
    (out_dir / "verified.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    return dict(
        status="downloaded",
        version=version,
        sha256=saved_asset.get("sha256"),
        size=saved_asset.get("size"),
        path=str(final_path),
    )


def _saved_secrets_for_redaction():
    secret_values = []
    for provider in (*DIRECT, "seed"):
        try:
            key = saved_key(provider)
            if key:
                secret_values.append(key)
        except Exception:
            pass
    try:
        from freefall import raixis_auth

        session = raixis_auth.default_store().load()
        if session is not None:
            for token in (session.access_token, session.refresh_token):
                if isinstance(token, str) and token:
                    secret_values.append(token)
    except Exception:
        pass
    for env_name in ("RAIXIS_ACCESS_TOKEN", "RAIXIS_REFRESH_TOKEN"):
        val = os.environ.get(env_name)
        if val:
            secret_values.append(val)
    return list(dict.fromkeys(secret_values))


def _redact_traceback_text(tb_text):
    try:
        from freefall.redact import redact

        out = redact(tb_text)
    except Exception:
        out = tb_text
    home = str(Path.home())
    if home and home not in ("/", "\\"):
        out = out.replace(home, "~")
    for secret in sorted(_saved_secrets_for_redaction(), key=len, reverse=True):
        if secret and len(secret) >= 8:
            out = out.replace(secret, "[redacted]")
    return out


def _log_redacted_exception(exc, *, op=None, stream=None):
    import traceback

    target = sys.stderr if stream is None else stream
    try:
        safe_op = op if isinstance(op, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,40}", op) else "unknown"
        tb = _redact_traceback_text(traceback.format_exc())
        print(f"ERROR stardive bridge_unhandled op={safe_op} exc={type(exc).__name__}", file=target)
        if tb and tb.strip() != "NoneType: None":
            print(tb.rstrip(), file=target)
        target.flush()
    except Exception:
        pass


def _service_logs_for_report(max_bytes=128 * 1024):
    log_dir = Path.home() / ".stardive" / "logs"
    out = []
    for name in (
        "stardive-brain.log",
        "stardive-brain.1.log",
        "desktop-service.log",
        "desktop-service.1.log",
        "desktop-bridge.log",
        "desktop-bridge.1.log",
        "desktop-client.log",
        "desktop-client.1.log",
        "desktop-client.2.log",
    ):
        path = log_dir / name
        try:
            if not path.is_file() or path.is_symlink():
                continue
            with path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - max_bytes))
                data = fh.read(max_bytes)
            out.append((name, data.decode("utf-8", "replace")))
        except OSError:
            continue
    return out


def _sanitize_report_field(val, default, *, secrets, home, max_len=128):
    if not isinstance(val, str):
        return default
    cleaned = " ".join(val.replace("\r", " ").replace("\n", " ").split())
    if not cleaned:
        return default
    try:
        from freefall.redact import redact

        cleaned = redact(cleaned)
    except Exception:
        pass
    if home and home not in ("/", "\\"):
        cleaned = cleaned.replace(home, "~")
    for secret in sorted(secrets, key=len, reverse=True):
        if secret and len(secret) >= 8:
            cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned[:max_len]


def _format_last_task_fact(raw):
    """Only emit structured task metadata (never raw prompt/title text), matching macOS DiagnosticReport."""
    if not isinstance(raw, dict):
        return "none"
    state = raw.get("state")
    if state not in ("done", "stopped", "error", "needs_input", "running", "active"):
        return "none"
    parts = [f"state={state}"]
    mode = raw.get("mode")
    if mode in ("drive", "background"):
        parts.append(f"mode={mode}")
    steps = raw.get("steps")
    if type(steps) is int and steps >= 0:
        parts.append(f"steps={steps}")
    seconds = raw.get("seconds")
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and math.isfinite(seconds) and seconds >= 0:
        parts.append(f"seconds={float(seconds):.1f}")
    return " ".join(parts)


def build_diagnostic_report(req):
    import platform as _plat
    from freefall import __version__, hotfix
    from freefall.agent_trace import filter_diagnostic_log_lines

    st = hotfix.runtime_status(brain_dir=ROOT / "brain")
    secrets = _saved_secrets_for_redaction()
    home_str = str(Path.home())
    raw_model_key = req.get("modelKey")
    model_key = raw_model_key if raw_model_key in ("saved", "missing", "not-needed", "none") else "none"
    lines = [
        "StarDive Diagnostic Report (Windows)",
        f"edition: {'official' if is_official_build() else 'open-source'}",
        f"effective_version: {st.get('effective_version') or __version__}",
        f"bundled_version: {st.get('bundled_version') or __version__}",
        f"patch_version: {st.get('patch_version') or 'none'}",
        f"patch_healthy: {bool(st.get('patch_healthy'))}",
        f"os: {_plat.system()} {_plat.release()} ({_plat.machine()})",
        f"python: {sys.version.split()[0]}",
        f"mode: {_sanitize_report_field(req.get('mode'), 'unknown', secrets=secrets, home=home_str, max_len=32)}",
        f"provider: {_sanitize_report_field(req.get('provider'), 'unknown', secrets=secrets, home=home_str, max_len=48)}",
        f"model: {_sanitize_report_field(req.get('model'), 'default', secrets=secrets, home=home_str, max_len=128)}",
        f"model_key: {model_key}",
        f"scope: {_sanitize_report_field(req.get('scope'), 'unknown', secrets=secrets, home=home_str, max_len=64)}",
        f"speech: {_sanitize_report_field(req.get('speech'), 'unknown', secrets=secrets, home=home_str, max_len=48)}",
        f"confirm_risky: {bool(req.get('confirmRisky', True))}",
        f"last_task: {_format_last_task_fact(req.get('lastTask'))}",
        "excluded: API keys, prompt text, screenshots, personal notes",
    ]
    for name, text in _service_logs_for_report():
        kept, left = filter_diagnostic_log_lines(text, secrets=secrets, home=home_str)
        lines.append("")
        lines.append(f"--- {name}: {len(kept)} lines kept, {left} left out ---")
        lines.extend(kept)
    return dict(report="\n".join(lines))


def compact_diagnostic_report(full_report: str, max_chars: int = 1900) -> str:
    """Keep the redacted facts header plus newest log tail lines within max_chars.

    Mirrors macOS `UserFeedback.compactDiagnosticReport(_:maxChars:)` so Raixis
    `actual_result` (2000-char server cap) never truncates system facts or fails validation.
    """
    trimmed = (full_report or "").strip()
    if len(trimmed) <= max_chars:
        return trimmed
    lines = trimmed.split("\n")
    split_idx = next((i for i, line in enumerate(lines) if line.startswith("--- ")), len(lines))
    header = "\n".join(lines[:split_idx])
    if len(header) >= max_chars:
        return header[: max(0, max_chars - 1)] + "…"
    sections: list[list[str]] = []
    for line in lines[split_idx:]:
        if line.startswith("--- ") or not sections:
            sections.append([line])
        else:
            sections[-1].append(line)
    notice = "\n…(older lines omitted)…\n"
    budget = max_chars - len(header) - len(notice)
    kept_sections: list[str] = []
    for section in sections:
        if budget <= 0:
            break
        tail: list[str] = []
        truncated = False
        for line in reversed(section):
            if not line and not tail:
                continue
            sep = (0 if not kept_sections else 1) if not tail else 1
            cost = len(line) + sep
            if cost > budget:
                truncated = True
                break
            tail.append(line)
            budget -= cost
        if tail:
            kept_sections.append("\n".join(reversed(tail)))
        if truncated:
            break
    if not kept_sections:
        return header
    return header + notice + "\n".join(kept_sections)


FEEDBACK_QR_DEFAULT_URL = "https://api.raixis.com/api/feedback/stardive-wechat-qr.png"
FEEDBACK_QR_MAX_BYTES = 2 * 1024 * 1024
FEEDBACK_QR_CACHE_NAME = "wechat-feedback-qr.png"
_FEEDBACK_QR_ALLOWED_HOSTS = ("raixis.com", "starixs.com")


def validate_feedback_qr_url(raw):
    """Only allow https:// URLs on raixis.com, starixs.com, or subdomains on port 443."""
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    if not trimmed:
        return None
    parsed = urllib.parse.urlsplit(trimmed)
    if parsed.scheme.lower() != "https":
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port not in (None, 443):
        return None
    host_raw = parsed.hostname
    netloc_host = parsed.netloc.split(":", 1)[0] if parsed.netloc else ""
    if not host_raw or "%" in netloc_host:
        return None
    stripped = host_raw[:-1] if host_raw.endswith(".") else host_raw
    if not stripped or stripped.startswith(".") or ".." in stripped:
        return None
    host = stripped.lower()
    labels = host.split(".")
    if not labels or any(
        not lb
        or lb.startswith("-")
        or lb.endswith("-")
        or not all("a" <= c <= "z" or "0" <= c <= "9" or c == "-" for c in lb)
        for lb in labels
    ):
        return None
    if not any(host == dom or host.endswith("." + dom) for dom in _FEEDBACK_QR_ALLOWED_HOSTS):
        return None
    return trimmed


def detect_feedback_qr_mime(data):
    """Validate image bytes (PNG/JPEG/WebP, <= 2 MiB) so HTML error pages never overwrite cache."""
    if not isinstance(data, (bytes, bytearray)):
        return None
    if len(data) < 12 or len(data) > FEEDBACK_QR_MAX_BYTES:
        return None
    head = bytes(data[:12])
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def _feedback_qr_cache_path():
    return Path.home() / ".stardive" / "cache" / FEEDBACK_QR_CACHE_NAME


def _read_cached_feedback_qr(cache_path):
    try:
        data = cache_path.read_bytes()
    except OSError:
        return None, None
    mime = detect_feedback_qr_mime(data)
    if not mime:
        return None, None
    return data, mime


def _write_cached_feedback_qr(cache_path, data):
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, cache_path)
    except OSError:
        pass


class _SafeQRRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not validate_feedback_qr_url(resolved):
            raise urllib.error.URLError("blocked unsafe QR redirect")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _download_feedback_qr(url, timeout=8.0):
    safe_url = validate_feedback_qr_url(url)
    if not safe_url:
        return None, None
    req = urllib.request.Request(
        safe_url,
        headers={
            "Accept": "image/png,image/jpeg,image/webp;q=0.9",
            "Cache-Control": "no-cache",
            "User-Agent": "StarDive-Windows",
        },
        method="GET",
    )
    opener = urllib.request.build_opener(_SafeQRRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", None) != 200:
                return None, None
            final_url = getattr(resp, "geturl", lambda: safe_url)()
            if not validate_feedback_qr_url(final_url):
                return None, None
            data = resp.read(FEEDBACK_QR_MAX_BYTES + 1)
    except Exception:
        return None, None
    mime = detect_feedback_qr_mime(data)
    if not mime:
        return None, None
    return data, mime


def fetch_feedback_qr(req, *, cache_path=None, fetcher=None):
    """Fetch/cache official WeChat feedback group QR with strict host & image-header checks."""
    if not is_official_build():
        return dict(ok=True, source="disabled", dataUrl="")
    target_cache = Path(cache_path) if cache_path is not None else _feedback_qr_cache_path()
    allow_remote = bool(req.get("remote", True))
    remote_url = validate_feedback_qr_url(FEEDBACK_QR_DEFAULT_URL)
    if allow_remote and remote_url:
        fetch_fn = fetcher if fetcher is not None else _download_feedback_qr
        data, mime = fetch_fn(remote_url)
        if data and mime:
            _write_cached_feedback_qr(target_cache, data)
            b64 = base64.b64encode(data).decode("ascii")
            return dict(ok=True, source="remote", dataUrl=f"data:{mime};base64,{b64}")
    cached_data, cached_mime = _read_cached_feedback_qr(target_cache)
    if cached_data and cached_mime:
        use_bundled = False
        try:
            cache_mtime = target_cache.stat().st_mtime
            for bundled in (ROOT / "ui" / FEEDBACK_QR_CACHE_NAME, ROOT / "StarDiveDesktop.exe"):
                if bundled.is_file() and bundled.stat().st_mtime > cache_mtime:
                    use_bundled = True
                    break
        except OSError:
            pass
        if not use_bundled:
            b64 = base64.b64encode(cached_data).decode("ascii")
            return dict(ok=True, source="cache", dataUrl=f"data:{cached_mime};base64,{b64}")
    return dict(ok=True, source="bundled", dataUrl="")


def _mic_uid(req):
    uid = req.get("micProfile", "default")
    if not isinstance(uid, str) or not re.fullmatch(r"default|[0-9a-f]{64}", uid):
        raise Failure("麦克风标识无效，请重新选择设备。")
    return uid


def _mic_profile(req):
    """Local capture only. Never forward samples to a provider or the runtime journal."""
    from freefall.audio.mic_calibration import MicProfileStore, analyze_calibration

    uid = _mic_uid(req)
    store = MicProfileStore()
    action = req.get("action")
    if action == "set-mode":
        mode = req.get("mode")
        if mode not in ("auto", "quiet", "nearfield"):
            raise Failure("请选择有效的收音灵敏度。")
        store.set_mode(uid, mode)
    elif action == "delete":
        store.delete_profile(uid)
    elif action == "calibrate":
        from freefall.audio.silero import SileroDetector
        from freefall.live.base import resample_pcm16

        raw = req.get("pcm")
        if not isinstance(raw, str) or len(raw) != 13 * 48000 * 4 // 3:
            raise Failure("录音不完整，请重新校准。")
        try:
            pcm = base64.b64decode(raw, validate=True)
            if len(pcm) != 13 * 48000:
                raise ValueError
        except ValueError:
            raise Failure("校准录音无效，请重试。") from None
        speech = pcm[3 * 48000 :]
        try:
            vad = SileroDetector(require_firered=True)
            if not vad.available or vad.backend != "firered":
                raise Failure("语音检测模型未就绪，请先准备模型。")
            analysis = analyze_calibration(
                resample_pcm16(pcm[: 3 * 48000], 24000, 16000),
                resample_pcm16(speech, 24000, 16000),
                vad=vad,
            )
        except ValueError:
            raise Failure("有效人声不足，请靠近麦克风自然朗读。") from None
        except RuntimeError:
            raise Failure("语音检测失败，请检查本机语音模型。") from None
        store.save_calibration(uid, "", analysis)
        if req.get("updateSpeaker") is True:
            # Only use already installed models. Updating a template never opts the user in.
            if not _windows_voice_models_ready():
                raise Failure("麦克风已校准。请先下载声纹模型，再更新个人声纹。")
            try:
                _enroll_voice_profile(speech, enabled=_voice_profile_status(mic_uid=uid)["enabled"], mic_uid=uid)
            except Failure as exc:
                raise Failure(f"麦克风已校准，声纹未更新。{exc}") from None
    elif action != "status":
        raise Failure("未知麦克风设置操作。")
    return store.status_payload(uid)


class _FallbackDpapiBackend:
    """Per-mic read/delete fallback shim when DpapiProfileBackend lacks fallback_path."""

    def __init__(self, primary, fallback):
        self._primary = primary
        self._fallback = fallback

    def read(self):
        data = self._primary.read()
        if data is not None:
            return data
        return self._fallback.read() if self._fallback is not None else None

    def write(self, data):
        self._primary.write(data)

    def delete(self):
        self._primary.delete()
        if self._fallback is not None:
            self._fallback.delete()


def _voice_profile_store(mic_uid=None):
    import hashlib
    import inspect
    from freefall.audio.speaker_profile import DpapiProfileBackend, SpeakerProfileStore, default_windows_profile_path

    legacy = default_windows_profile_path()
    norm_uid = mic_uid.strip() if isinstance(mic_uid, str) else ""
    if not norm_uid or norm_uid == "default":
        norm_uid = None
    if "mic_uid" in inspect.signature(default_windows_profile_path).parameters:
        primary = default_windows_profile_path(mic_uid=norm_uid)
    elif norm_uid:
        digest = hashlib.sha256(norm_uid.encode("utf-8")).hexdigest()[:24]
        primary = legacy.parent / f"speaker-eres2netv2-v1-{digest}.bin"
    else:
        primary = legacy
    fallback = legacy if primary != legacy else None
    if "fallback_path" in inspect.signature(DpapiProfileBackend.__init__).parameters:
        backend = DpapiProfileBackend(primary, fallback_path=fallback)
    elif fallback is not None:
        backend = _FallbackDpapiBackend(DpapiProfileBackend(primary), DpapiProfileBackend(fallback))
    else:
        backend = DpapiProfileBackend(primary)
    return SpeakerProfileStore(backend, mic_uid=norm_uid)


def _voice_profile_status(mic_uid=None):
    from freefall.audio import speaker_embedding as speaker
    from freefall.audio.speaker_profile import SpeakerProfileError, has_legacy_windows_profile

    store = _voice_profile_store(mic_uid=mic_uid)
    try:
        record = store.load(expected_model_sha256=speaker.MODEL_SHA256)
    except SpeakerProfileError:
        return dict(enrolled=False, enabled=False, broken=True, migrated=False)
    if record is not None:
        return dict(enrolled=True, enabled=bool(record.enabled), broken=False, migrated=False)
    return dict(enrolled=False, enabled=False, broken=False, migrated=has_legacy_windows_profile())


def _windows_voice_models_ready() -> bool:
    from freefall.audio import speaker_embedding as speaker

    root = speaker.default_speaker_models_root()
    try:
        speaker.checked(root, speaker.SPEAKER)
    except speaker.SpeakerModelUnavailableError:
        return False
    return speaker.firered_dir(root) is not None


def _ensure_windows_voice_models():
    from freefall.audio import speaker_embedding as speaker

    root = speaker.default_speaker_models_root()
    if speaker.firered_dir(root) is not None:
        names = (speaker.SPEAKER,)
    else:
        names = (speaker.SPEAKER, speaker.FIRERED, speaker.CMVN)

    def report(name, received, total):
        # The ERes2NetV2 release is pinned by SHA-256. Some mirrors omit Content-Length.
        if not total and name == speaker.SPEAKER:
            total = 71_441_527
        emit("voice_model_progress", received=received, total=total, speaker=name == speaker.SPEAKER)

    try:
        speaker.prepare_models(root, names=names, on_download=report)
    except speaker.SpeakerModelUnavailableError:
        raise Failure("声纹模型下载或校验失败，请检查网络后重试。") from None
    return root


def _enroll_voice_profile(pcm_bytes: bytes, *, enabled: bool = True, mic_uid=None):
    from freefall.audio import speaker_embedding as speaker
    from freefall.audio.speaker_profile import cleanup_legacy_windows_profiles
    from freefall.live.base import resample_pcm16

    if not 4 * 48000 <= len(pcm_bytes) <= 15 * 48000 or len(pcm_bytes) % 2:
        raise Failure("声纹录音长度无效，请独自连续朗读 10 秒。")
    root = _ensure_windows_voice_models()
    pcm16k = resample_pcm16(pcm_bytes, 24000, 16000)
    try:
        vector = speaker.SpeakerEncoder(root).enroll_16k(pcm16k)
    except ValueError:
        raise Failure("未录到足够清晰的人声，请保持安静环境独自朗读 10 秒。") from None
    except speaker.SpeakerModelUnavailableError:
        raise Failure("本机声纹模型未就绪，请检查安装环境或重新准备模型。") from None
    store = _voice_profile_store(mic_uid=mic_uid)
    store.save_enrollment(vector, model_sha256=speaker.MODEL_SHA256, enabled=bool(enabled))
    cleanup_legacy_windows_profiles()
    return _voice_profile_status(mic_uid=mic_uid)


def _toggle_voice_profile(enabled: bool, *, mic_uid=None):
    from freefall.audio import speaker_embedding as speaker
    from freefall.audio.speaker_profile import SpeakerProfileError

    store = _voice_profile_store(mic_uid=mic_uid)
    try:
        store.set_enabled(bool(enabled), expected_model_sha256=speaker.MODEL_SHA256)
    except SpeakerProfileError:
        raise Failure("请先录制个人声纹后再开启过滤。") from None
    return _voice_profile_status(mic_uid=mic_uid)


def _delete_voice_profile(*, mic_uid=None):
    from freefall.audio.speaker_profile import cleanup_legacy_windows_profiles

    _voice_profile_store(mic_uid=mic_uid).delete()
    cleanup_legacy_windows_profiles()
    return _voice_profile_status(mic_uid=mic_uid)


def filter_voice_pcm(pcm: bytes, *, mic_uid=None) -> bytes:
    """Filter single-shot 24 kHz PCM16 audio with strict FireRedVAD + optional ERes2NetV2 owner check."""
    from freefall.audio import speaker_embedding as speaker
    from freefall.audio.speaker_profile import SpeakerProfileError, WindowsVoiceFilter

    store = _voice_profile_store(mic_uid=mic_uid)
    try:
        profile = store.load(expected_model_sha256=speaker.MODEL_SHA256)
    except SpeakerProfileError:
        raise Failure("本机声纹无法读取，请前往「设置 → 语音」删除并重新录制。") from None
    encoder = None
    if profile is not None and profile.enabled:
        root = speaker.default_speaker_models_root()
        if not speaker.models_ready(root):
            raise Failure("本机个人声纹模型未就绪，请前往「设置 → 语音」修复或关闭个人声纹。")
        encoder = speaker.SpeakerEncoder(root)
    try:
        return WindowsVoiceFilter(profile=profile, encoder=encoder).process(pcm)
    except SpeakerProfileError as exc:
        raise Failure(str(exc)) from None


def speech_language(req):
    if is_official_build():
        return ""
    code = req.get("speechLanguage")
    return code if code in ("zh", "yue", "en", "ja", "ko", "es", "fr", "de", "pt", "ar", "hi", "ru") else ""


if __name__ == "__main__":
    request = {}
    try:
        request, extra = read_request()
        if request.get("op") in ({"asr_model", "logout"} | WATCH_KEY_OPS):
            threading.Thread(target=watch_shutdown, daemon=True).start()
        emit("result", value=run(request, extra))
    except Failure as exc:
        emit("failure", text=str(exc))
    except sp.TimeoutExpired:
        emit("failure", text="等待服务超时，请重试。")
    except Exception as exc:
        _log_redacted_exception(exc, op=request.get("op") if isinstance(request, dict) else None)
        emit("failure", text="本机操作失败，请检查运行环境和权限。")
    # Drain queued stdout lines (especially the terminal result/failure) before os._exit(0).
    flush_emit()
    # A daemon may be blocked in stdin.readline at interpreter shutdown.
    os._exit(0)
