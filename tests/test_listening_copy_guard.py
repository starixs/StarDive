"""Offline guard enforcing canonical Chinese '聆听' voice-listening copy across all platforms."""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from freefall import raixis_auth
from freefall.audio import mic_calibration
from freefall.live.ark import ArkConversation
from freefall.live.qwen_direct import RAIXIS_STARDIVE, QwenDirectLiveAgent
from freefall.live.seed_realtime import SeedRealtimeBackend
from freefall.providers.base import ProviderError
from freefall.stardive.adapters import qwen_realtime

REPO_ROOT = Path(__file__).resolve().parents[1]

# Active production sources, packaging, website, protocol, workflows, scripts, skills, and docs.
# Immutable historical records (docs/release-notes/, docs/tech-backlog/) are excluded below.
_SCAN_ROOTS: tuple[Path, ...] = (
    REPO_ROOT / ".github",
    REPO_ROOT / "app" / "Sources",
    REPO_ROOT / "app" / "Resources",
    REPO_ROOT / "clients" / "brain",
    REPO_ROOT / "clients" / "core",
    REPO_ROOT / "clients" / "linux",
    REPO_ROOT / "clients" / "protocol",
    REPO_ROOT / "clients" / "windows",
    REPO_ROOT / "clients" / "windows-app",
    REPO_ROOT / "windows-ui",
    REPO_ROOT / "src" / "freefall",
    REPO_ROOT / "protocol",
    REPO_ROOT / "website",
    REPO_ROOT / "scripts",
    REPO_ROOT / "skills",
    REPO_ROOT / "docs",
    REPO_ROOT / "AGENTS.md",
    REPO_ROOT / "CLAUDE.md",
    REPO_ROOT / "NOTICE.md",
    REPO_ROOT / "README.md",
    REPO_ROOT / "README.zh-CN.md",
    REPO_ROOT / "DOUBAO.zh-CN.md",
    REPO_ROOT / "SECURITY.md",
    REPO_ROOT / "CONTRIBUTING.md",
    REPO_ROOT / "MCP-CLIENTS.md",
)

_SCAN_SUFFIXES: frozenset[str] = frozenset(
    {
        ".swift",
        ".rs",
        ".py",
        ".js",
        ".cjs",
        ".ts",
        ".tsx",
        ".html",
        ".css",
        ".json",
        ".md",
        ".strings",
        ".wxs",
        ".nsi",
        ".toml",
        ".sh",
        ".ps1",
        ".cmd",
        ".yml",
        ".yaml",
        ".desktop",
        ".srt",
    }
)

_EXCLUDED_DIR_NAMES: frozenset[str] = frozenset(
    {
        ".build",
        "build",
        "dist",
        "out",
        "stage",
        "target",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
        "site-packages",
    }
)
_EXCLUDED_PREFIXES: tuple[str, ...] = (
    "docs/release-notes/",
    "docs/tech-backlog/",
    "clients/windows/packaging/out/",
)

# Narrow allowlist for legitimate TCP loopback port-listening messages and the contract rule
# sentence that explicitly names the retired terms.
_ALLOWED_TERM_SNIPPETS: dict[str, tuple[str, ...]] = {
    "clients/windows-app/src-tauri/src/brain_manager.rs": (
        "StarDive 本机服务在监听 {} 前提前退出",
        "无效的 StarDive 监听地址：",
        "StarDive 本机服务仅允许监听本机回环地址。",
    ),
    "docs/design/client-contract.md": ("zero voice-listening `监听` or `倾听`",),
}


def _should_scan(path: Path) -> bool:
    if not path.is_file() or path.suffix not in _SCAN_SUFFIXES:
        return False
    rel_path = path.relative_to(REPO_ROOT)
    if any(part in _EXCLUDED_DIR_NAMES for part in rel_path.parts):
        return False
    return not rel_path.as_posix().startswith(_EXCLUDED_PREFIXES)


def _iter_scan_files() -> list[Path]:
    rel_roots: list[str] = []
    for root in _SCAN_ROOTS:
        assert root.exists(), f"Expected scan root to exist: {root.relative_to(REPO_ROOT)}"
        rel_roots.append(root.relative_to(REPO_ROOT).as_posix())

    if (REPO_ROOT / ".git").exists():
        try:
            proc = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.quotepath=false",
                    "ls-files",
                    "-z",
                    "--cached",
                    "--others",
                    "--exclude-standard",
                    "--",
                    *rel_roots,
                ],
                cwd=REPO_ROOT,
                capture_output=True,
                check=False,
            )
        except OSError:
            proc = None
        if proc is not None and proc.returncode == 0:
            files = [
                REPO_ROOT / entry
                for entry in sorted(set(proc.stdout.decode("utf-8", errors="surrogateescape").split("\0")))
                if entry and _should_scan(REPO_ROOT / entry)
            ]
            assert files, "git ls-files returned no scannable files"
            return files

    files: list[Path] = []
    for root in _SCAN_ROOTS:
        if root.is_file():
            if _should_scan(root):
                files.append(root)
            continue
        for path in sorted(root.rglob("*")):
            if _should_scan(path):
                files.append(path)
    assert files, "filesystem scan returned no scannable files"
    return files


def _load_windows_bridge(monkeypatch: pytest.MonkeyPatch):
    stub = SimpleNamespace(
        apps=lambda: [],
        dismissible_dialog=None,
        focus_bound_app=lambda *a, **kw: None,
        prepare_bound_app=lambda *a, **kw: None,
        screens=lambda: [],
        u=SimpleNamespace(),
    )
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setitem(sys.modules, "native", stub)
    bridge_path = REPO_ROOT / "clients" / "windows-app" / "bridge.py"
    spec = importlib.util.spec_from_file_location("stardive_win_bridge_copy_test", bridge_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_active_code_protocol_and_docs_use_canonical_lingting_copy() -> None:
    """Voice-listening Chinese copy must use '聆听' consistently (zero '监听'/'倾听' leaks)."""
    leaks: list[str] = []
    for path in _iter_scan_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        allowed_snippets = _ALLOWED_TERM_SNIPPETS.get(rel, ())
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            remaining = line
            for snippet in allowed_snippets:
                remaining = remaining.replace(snippet, "")
            if "倾听" in remaining:
                leaks.append(f"{rel}:{lineno}: unexpected '倾听': {line.strip()}")
            if "监听" in remaining:
                leaks.append(f"{rel}:{lineno}: unexpected '监听': {line.strip()}")
    assert not leaks, "Found non-canonical listening wording:\n" + "\n".join(leaks)


def test_runtime_hosted_and_calibration_messages_use_lingting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runtime error/report helpers across adapters and Windows bridge emit '聆听'."""
    from websockets.exceptions import ConnectionClosedError, InvalidStatus
    from websockets.frames import Close

    # 1. Qwen realtime hosted & refusal error messages
    assert (
        qwen_realtime.hosted_error(InvalidStatus(SimpleNamespace(status_code=402)))
        == "锐识积分不足，请充值后恢复聆听。"
    )
    assert (
        qwen_realtime.hosted_error(ConnectionClosedError(Close(4402, "quota"), None, None))
        == "锐识积分不足，请充值后恢复聆听。"
    )
    assert (
        qwen_realtime.hosted_error(ConnectionClosedError(Close(4429, "limit"), None, None))
        == "锐识实时连接过多，请关闭其他聆听后重试。"
    )
    assert (
        qwen_realtime.realtime_error_message({"code": "insufficient_credits_402"}, hosted=True)
        == "锐识积分不足，请充值后恢复聆听。"
    )

    # 2. QwenDirectLiveAgent missing hosted voice session error
    session = SimpleNamespace(
        platform="macos",
        capabilities=(),
        cfg=SimpleNamespace(data_dir=""),
        can_open=True,
        voice_session_id="",
    )
    with pytest.raises(ProviderError, match="^缺少锐识语音会话，请重新启动聆听。$"):
        QwenDirectLiveAgent(session, RAIXIS_STARDIVE, db_path=":memory:")

    # 3. SeedRealtimeBackend WS 4402 close and HTTP 402 error
    seed = SeedRealtimeBackend(api_key="", hosted_session="sid-test")

    class _ClosingWS:
        async def recv(self):
            raise ConnectionClosedError(Close(4402, "quota"), None, None)

    with pytest.raises(ConnectionClosedError):
        asyncio.run(seed._receive(_ClosingWS()))
    assert seed.terminal_error == "锐识积分不足，请充值后恢复聆听"

    def _raise_402():
        raise raixis_auth.RaixisAuthError("payment required", status_code=402)

    monkeypatch.setattr(raixis_auth, "get_access_token", _raise_402)
    with pytest.raises(ProviderError, match="^锐识积分不足，请充值后恢复聆听$"):
        asyncio.run(seed.connect("", ()))
    assert seed.terminal_error == "锐识积分不足，请充值后恢复聆听"

    # 4. ArkConversation 402 terminal messages (Raixis + Ark direct)
    ark_agent = ArkConversation.__new__(ArkConversation)
    ark_agent.backend = SimpleNamespace()
    raixis_402 = ProviderError("quota", status=402)
    raixis_402.vendor = "raixis"
    assert ark_agent._terminal_provider_message(raixis_402) == "锐识积分不足，请充值后恢复聆听。"
    ark_402 = ProviderError("quota", status=402)
    assert ark_agent._terminal_provider_message(ark_402) == "方舟账户余额不足（HTTP 402），请充值后恢复聆听。"

    # 5. Mic calibration empty summary
    assert mic_calibration.format_eval_report([]) == "暂无聆听记录。"

    # 6. Windows bridge exact pass-through and wrapped substring fallback
    bridge = _load_windows_bridge(monkeypatch)
    assert "锐识积分不足，请充值后恢复聆听。" in bridge.HOSTED_QWEN_LIVE_MESSAGES
    assert "锐识实时连接过多，请关闭其他聆听后重试。" in bridge.HOSTED_QWEN_LIVE_MESSAGES
    assert "缺少锐识语音会话，请重新启动聆听。" in bridge.HOSTED_QWEN_LIVE_MESSAGES
    assert "当前画面或内容未通过安全审核，请切换窗口或换一种说法重试。" in bridge.HOSTED_QWEN_LIVE_MESSAGES
    assert all("监听" not in m and "倾听" not in m for m in bridge.HOSTED_QWEN_LIVE_MESSAGES)
    assert bridge.problem("锐识积分不足，请充值后恢复聆听。", provider="raixis") == "锐识积分不足，请充值后恢复聆听。"
    assert (
        bridge.problem("锐识实时连接过多，请关闭其他聆听后重试。", provider="raixis")
        == "锐识实时连接过多，请关闭其他聆听后重试。"
    )
    assert (
        bridge.problem("缺少锐识语音会话，请重新启动聆听。", provider="raixis") == "缺少锐识语音会话，请重新启动聆听。"
    )
    assert (
        bridge.problem("当前画面或内容未通过安全审核，请切换窗口或换一种说法重试。", provider="raixis")
        == "当前画面或内容未通过安全审核，请切换窗口或换一种说法重试。"
    )
    assert (
        bridge.problem("ProviderError: 锐识积分不足，请充值后恢复聆听 (HTTP 402)", provider="raixis")
        == "锐识积分不足，请充值后恢复聆听"
    )
    assert (
        bridge.problem("Gateway 422: 本次内容未通过安全审核，请调整后重试", provider="raixis")
        == "本次内容未通过安全审核，请调整后重试"
    )
    assert (
        bridge.problem("Gateway 429: 锐识实时语音请求过多，请稍后重试", provider="raixis")
        == "锐识实时语音请求过多，请稍后重试"
    )
