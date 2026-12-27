"""Static HTML pages for the Raixis local OAuth loopback callback.

All variants are pre-rendered at import time from static copy and a single
stylesheet so request parameters (`code`, `state`, `error`, path, headers) can
never be reflected into the response body.

Security properties:
- Zero JavaScript (`default-src 'none'`).
- Zero external network requests (brand mark and favicon are embedded SVG).
- Strict `style-src 'sha256-...'` without `'unsafe-inline'`.
- Explicit `base-uri 'none'`, `form-action 'none'`, `frame-ancestors 'none'`.
"""

from __future__ import annotations

import base64
import hashlib
import math
from dataclasses import dataclass
from typing import Literal

CallbackKind = Literal["ok", "already", "denied", "bad_state", "missing_code", "not_found"]
CallbackLang = Literal["zh", "en"]
CallbackTone = Literal["success", "warning", "danger", "neutral"]

# Official StarDive emblem geometry (matches clients/linux/packaging/stardive.svg
# and app/Sources/FreefallClient/UI/SeedMark.swift).
_EMBLEM_PATH = (
    "M46.41 2.39 C18.94 6.39 0.89 36.7 10.16 63.3 C10.95 65.52 11.1 65.48 15.05 61.58 "
    "C20.34 56.39 20.5 56.11 19.7 53.65 C17.22 45.73 19.74 32.48 25.39 24.07 "
    "C40.99 0.83 71.56 0.39 89.24 23.11 C90.76 25.04 89.86 23.18 87.96 20.37 "
    "C78.72 6.85 62.89 0 46.41 2.39 Z "
    "M76.54 23.18 C75.74 25.95 74.22 27.74 71.67 29.03 C69.6 30.02 69.07 30.71 70.32 30.71 "
    "C72.68 30.71 75.62 33.9 76.82 37.71 C77.07 38.47 77.73 38.54 77.73 37.81 "
    "C77.73 35.8 80.7 32.24 83.36 31.07 C85.24 30.23 85.4 29.83 83.98 29.51 "
    "C81.54 28.99 78.35 25.52 77.87 22.87 C77.52 21.09 77.14 21.2 76.54 23.18 Z "
    "M53.68 21.96 C48.95 22.94 39.67 25.36 39.67 25.56 C39.67 25.74 40.6 25.88 41.76 25.88 "
    "C45.21 25.88 47.17 27.05 46.77 28.89 C46.59 29.72 39.47 40.03 26.04 58.91 "
    "C21.92 64.68 17.88 69 15.22 70.49 C13.35 71.54 13.35 71.5 15.67 75.2 "
    "C18.43 79.67 17.99 79.42 21.76 78.14 C30.58 75.06 30.99 74.58 50.22 46.28 "
    "C52.47 42.97 55.92 37.96 57.87 35.18 C63.95 26.5 64.3 25.74 62.99 23.84 "
    "C61.77 22.1 57.25 21.2 53.68 21.96 Z "
    "M91.05 38.95 C87.72 41.66 77.41 49.36 74.79 51.13 C67.93 55.72 67.21 55.35 60.95 43.59 "
    "C59.66 41.23 59.91 41.09 56.39 46.17 C50.04 55.38 50.43 53.72 53.68 58.94 "
    "C59.87 68.81 64.27 68.31 81.15 55.86 C83.94 53.79 84.02 53.79 83.75 56.55 "
    "C83.32 60.68 81.98 65.25 79.8 69.64 C69.07 91.46 46.31 97.89 25.28 85.03 "
    "C21.95 83 22.1 83.78 25.55 86.66 C38.87 97.75 55.04 100 69.93 92.84 "
    "C88.07 84.13 99.11 61.74 94.87 42.14 C93.67 36.59 93.81 36.7 91.05 38.95 Z"
)

_FAVICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">'
    '<defs><linearGradient id="t" x1="18%" y1="4%" x2="82%" y2="96%">'
    '<stop offset="0%" stop-color="#22242c"/>'
    '<stop offset="48%" stop-color="#15161c"/>'
    '<stop offset="100%" stop-color="#0d0e13"/>'
    "</linearGradient></defs>"
    '<rect x="7" y="7" width="114" height="114" rx="28" fill="url(#t)" stroke="#383b46" stroke-width="2"/>'
    f'<g transform="translate(28,28) scale(0.72)"><path fill="#f0f0ed" d="{_EMBLEM_PATH}"/></g>'
    "</svg>"
)

_FAVICON_DATA_URI = "data:image/svg+xml;base64," + base64.b64encode(_FAVICON_SVG.encode("utf-8")).decode("ascii")

_BRAND_MARK_SVG = (
    '<svg class="brand-mark" viewBox="0 0 128 128" width="28" height="28" aria-hidden="true">'
    '<defs><linearGradient id="sd-tile" x1="18%" y1="4%" x2="82%" y2="96%">'
    '<stop offset="0%" stop-color="#22242c"/>'
    '<stop offset="48%" stop-color="#15161c"/>'
    '<stop offset="100%" stop-color="#0d0e13"/>'
    "</linearGradient></defs>"
    '<rect x="7" y="7" width="114" height="114" rx="28" fill="url(#sd-tile)" stroke="#383b46" stroke-width="2"/>'
    f'<g transform="translate(28,28) scale(0.72)"><path fill="#f0f0ed" d="{_EMBLEM_PATH}"/></g>'
    "</svg>"
)

_STATUS_ICONS: dict[CallbackTone, str] = {
    "success": (
        '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" '
        'stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M5.5 12.5l4.2 4.2L18.5 7.8"/>'
        "</svg>"
    ),
    "warning": (
        '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="12" cy="12" r="8.5"/>'
        '<path d="M8.5 12h7"/>'
        "</svg>"
    ),
    "danger": (
        '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="12" cy="12" r="8.5"/>'
        '<path d="M12 8.2v4.6"/>'
        '<circle cx="12" cy="15.8" r=".9" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
    "neutral": (
        '<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="12" cy="12" r="8.5"/>'
        '<path d="M12 11.2v4.5"/>'
        '<circle cx="12" cy="8.2" r=".9" fill="currentColor" stroke="none"/>'
        "</svg>"
    ),
}

_HINT_ICON_SVG = (
    '<svg class="hint-icon" viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor" '
    'stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M3.5 8h8.5"/>'
    '<path d="M8.5 4.5L12 8l-3.5 3.5"/>'
    "</svg>"
)

# Palette matches StarDive macOS `Theme.Variant.paper` (light + dark).
_CALLBACK_CSS = """
:root {
  color-scheme: light dark;
  --bg: #F5F6F8;
  --card: #FFFFFF;
  --quiet: #ECEEF2;
  --border: #E7E9EE;
  --border-strong: #D2D6DF;
  --ink: #111318;
  --ink-2: #525866;
  --ink-3: #6B7280;
  --shadow: 0 1px 2px rgba(17, 19, 24, 0.04), 0 12px 32px rgba(17, 19, 24, 0.07);
  --tone-fg: #525866;
  --tone-bg: #ECEEF2;
  --tone-border: #D2D6DF;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #12141A;
    --card: #1E2128;
    --quiet: #252932;
    --border: #2A2E38;
    --border-strong: #3D4352;
    --ink: #F5F6FA;
    --ink-2: #B4BAC6;
    --ink-3: #8C93A3;
    --shadow: 0 1px 2px rgba(0, 0, 0, 0.28), 0 16px 40px rgba(0, 0, 0, 0.42);
    --tone-fg: #B4BAC6;
    --tone-bg: #252932;
    --tone-border: #3D4352;
  }
}
.tone-success {
  --tone-fg: #0E6B48;
  --tone-bg: #E8F6EF;
  --tone-border: #C3E6D5;
}
.tone-warning {
  --tone-fg: #8F4F00;
  --tone-bg: #FEF4E3;
  --tone-border: #F2D7A6;
}
.tone-danger {
  --tone-fg: #C22538;
  --tone-bg: #FDECEE;
  --tone-border: #F3C4CB;
}
@media (prefers-color-scheme: dark) {
  .tone-success {
    --tone-fg: #6FD4A8;
    --tone-bg: #153127;
    --tone-border: #245542;
  }
  .tone-warning {
    --tone-fg: #FFBF66;
    --tone-bg: #342A1B;
    --tone-border: #5A4524;
  }
  .tone-danger {
    --tone-fg: #FF8594;
    --tone-bg: #3B1E26;
    --tone-border: #632D3B;
  }
}
@media (prefers-contrast: more) {
  :root {
    --border: var(--border-strong);
  }
}
* {
  box-sizing: border-box;
}
html, body {
  margin: 0;
  min-height: 100%;
}
body {
  min-height: 100vh;
  min-height: 100dvh;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 24px 20px 8vh;
  background: var(--bg);
  color: var(--ink);
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei UI", "Segoe UI", system-ui, sans-serif;
  -webkit-font-smoothing: antialiased;
  text-rendering: optimizeLegibility;
}
.shell {
  width: 100%;
  max-width: 440px;
  display: flex;
  flex-direction: column;
  gap: 14px;
  animation: card-enter 180ms cubic-bezier(0.2, 0.8, 0.2, 1) both;
}
.card {
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 18px;
  box-shadow: var(--shadow);
  overflow: hidden;
}
.head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 18px 24px;
  border-bottom: 1px solid var(--border);
}
.brand {
  display: inline-flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}
.brand-mark {
  display: block;
  flex: none;
  border-radius: 7px;
}
.wordmark {
  font-family: "Avenir Next", -apple-system, BlinkMacSystemFont, "SF Pro Display", "Segoe UI", system-ui, sans-serif;
  font-size: 16px;
  font-weight: 600;
  letter-spacing: -0.025em;
  color: var(--ink);
}
.pill {
  display: inline-flex;
  align-items: center;
  padding: 4px 10px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 600;
  line-height: 1.25;
  color: var(--tone-fg);
  background: var(--tone-bg);
  border: 1px solid var(--tone-border);
  white-space: nowrap;
}
.content {
  padding: 28px 24px 24px;
}
.badge {
  width: 44px;
  height: 44px;
  border-radius: 12px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  color: var(--tone-fg);
  background: var(--tone-bg);
  border: 1px solid var(--tone-border);
  margin-bottom: 18px;
}
h1 {
  margin: 0 0 8px;
  font-size: 20px;
  font-weight: 600;
  line-height: 1.35;
  letter-spacing: -0.015em;
  color: var(--ink);
}
.desc {
  margin: 0;
  font-size: 14px;
  line-height: 1.65;
  color: var(--ink-2);
  text-wrap: pretty;
}
.hint {
  margin-top: 22px;
  padding: 12px 14px;
  border-radius: 12px;
  background: var(--quiet);
  color: var(--ink-2);
  font-size: 13px;
  line-height: 1.6;
  display: flex;
  align-items: flex-start;
  gap: 8px;
  text-wrap: pretty;
}
.hint-icon {
  flex: none;
  margin-top: 3px;
  color: var(--ink-3);
}
.meta {
  text-align: center;
  font-size: 12px;
  line-height: 1.5;
  color: var(--ink-3);
  margin: 0;
}
@keyframes card-enter {
  from {
    opacity: 0;
    transform: translateY(6px);
  }
  to {
    opacity: 1;
    transform: translateY(0);
  }
}
@media (prefers-reduced-motion: reduce) {
  .shell {
    animation: none;
  }
}
@media (max-width: 420px) {
  body {
    padding: 16px 14px 6vh;
  }
  .head {
    padding: 16px 18px;
  }
  .content {
    padding: 22px 18px 20px;
  }
}
""".strip()

CALLBACK_STYLE_SHA256 = base64.b64encode(hashlib.sha256(_CALLBACK_CSS.encode("utf-8")).digest()).decode("ascii")
CALLBACK_CSP = (
    "default-src 'none'; "
    f"style-src 'sha256-{CALLBACK_STYLE_SHA256}'; "
    "img-src data:; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


@dataclass(frozen=True)
class _PageCopy:
    tone: CallbackTone
    doc_title: str
    pill: str
    heading: str
    body: str
    hint: str
    footer: str


_FOOTER_ZH = "StarDive · 本地登录回调"
_FOOTER_EN = "StarDive · Local sign-in callback"

_COPY: dict[tuple[CallbackKind, CallbackLang], _PageCopy] = {
    ("ok", "zh"): _PageCopy(
        tone="success",
        doc_title="已登录 · StarDive",
        pill="授权完成",
        heading="已登录 StarDive",
        body="锐识账号授权已完成，正在同步到 StarDive。",
        hint="StarDive 将自动切回前台，现在可以关闭此标签页。",
        footer=_FOOTER_ZH,
    ),
    ("ok", "en"): _PageCopy(
        tone="success",
        doc_title="Signed in · StarDive",
        pill="Authorized",
        heading="Signed in to StarDive",
        body="Your Raixis account is authorized and syncing with StarDive.",
        hint="StarDive will return to the front automatically. You can close this tab now.",
        footer=_FOOTER_EN,
    ),
    ("already", "zh"): _PageCopy(
        tone="success",
        doc_title="登录已完成 · StarDive",
        pill="已完成",
        heading="登录已完成",
        body="本次登录已处理完成，无需重复授权。",
        hint="现在可以关闭此标签页，返回 StarDive 继续使用。",
        footer=_FOOTER_ZH,
    ),
    ("already", "en"): _PageCopy(
        tone="success",
        doc_title="Sign-in completed · StarDive",
        pill="Completed",
        heading="Sign-in already completed",
        body="This sign-in was already processed. No further action is needed.",
        hint="You can close this tab and return to StarDive.",
        footer=_FOOTER_EN,
    ),
    ("denied", "zh"): _PageCopy(
        tone="warning",
        doc_title="已取消登录 · StarDive",
        pill="已取消",
        heading="已取消登录",
        body="本次账号授权已取消或被拒绝，StarDive 尚未登录。",
        hint="如需登录，请返回 StarDive 重试，然后关闭此标签页。",
        footer=_FOOTER_ZH,
    ),
    ("denied", "en"): _PageCopy(
        tone="warning",
        doc_title="Sign-in canceled · StarDive",
        pill="Canceled",
        heading="Sign-in canceled",
        body="Authorization was canceled or denied. StarDive was not signed in.",
        hint="Return to StarDive if you want to try again, then close this tab.",
        footer=_FOOTER_EN,
    ),
    ("bad_state", "zh"): _PageCopy(
        tone="danger",
        doc_title="登录链接已失效 · StarDive",
        pill="校验失败",
        heading="登录请求无效或已过期",
        body="安全校验未通过，链接可能已过期或来自旧会话。",
        hint="请关闭此标签页，返回 StarDive 重新发起登录。",
        footer=_FOOTER_ZH,
    ),
    ("bad_state", "en"): _PageCopy(
        tone="danger",
        doc_title="Invalid sign-in · StarDive",
        pill="Invalid",
        heading="Invalid sign-in request",
        body="Security verification failed. The link may have expired or come from an older attempt.",
        hint="Close this tab and start sign-in again from StarDive.",
        footer=_FOOTER_EN,
    ),
    ("missing_code", "zh"): _PageCopy(
        tone="danger",
        doc_title="登录未完成 · StarDive",
        pill="缺少凭证",
        heading="未收到授权凭证",
        body="回调缺少必要的授权信息，本次登录未能完成。",
        hint="请关闭此标签页，返回 StarDive 重新发起登录。",
        footer=_FOOTER_ZH,
    ),
    ("missing_code", "en"): _PageCopy(
        tone="danger",
        doc_title="Sign-in incomplete · StarDive",
        pill="Incomplete",
        heading="Missing authorization code",
        body="The sign-in callback did not include the required authorization details.",
        hint="Close this tab and start sign-in again from StarDive.",
        footer=_FOOTER_EN,
    ),
    ("not_found", "zh"): _PageCopy(
        tone="neutral",
        doc_title="页面不存在 · StarDive",
        pill="404",
        heading="页面不存在",
        body="此本地地址仅用于接收 StarDive 登录回调。",
        hint="现在可以关闭此标签页并返回 StarDive。",
        footer=_FOOTER_ZH,
    ),
    ("not_found", "en"): _PageCopy(
        tone="neutral",
        doc_title="Not found · StarDive",
        pill="404",
        heading="Not found",
        body="This local address is only used for StarDive sign-in callbacks.",
        hint="You can close this tab and return to StarDive.",
        footer=_FOOTER_EN,
    ),
}


def _build_html(lang: CallbackLang, copy: _PageCopy) -> str:
    html_lang = "zh-CN" if lang == "zh" else "en"
    icon_svg = _STATUS_ICONS[copy.tone]
    return (
        f"<!doctype html>"
        f'<html lang="{html_lang}">'
        "<head>"
        '<meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta name="color-scheme" content="light dark">'
        f"<title>{copy.doc_title}</title>"
        f'<link rel="icon" type="image/svg+xml" href="{_FAVICON_DATA_URI}">'
        f"<style>{_CALLBACK_CSS}</style>"
        "</head>"
        "<body>"
        f'<div class="shell tone-{copy.tone}">'
        '<main class="card" role="main">'
        '<header class="head">'
        f'<div class="brand">{_BRAND_MARK_SVG}<span class="wordmark">StarDive</span></div>'
        f'<span class="pill">{copy.pill}</span>'
        "</header>"
        '<section class="content">'
        f'<div class="badge" aria-hidden="true">{icon_svg}</div>'
        f"<h1>{copy.heading}</h1>"
        f'<p class="desc">{copy.body}</p>'
        f'<div class="hint" role="note">{_HINT_ICON_SVG}<span>{copy.hint}</span></div>'
        "</section>"
        "</main>"
        f'<p class="meta">{copy.footer}</p>'
        "</div>"
        "</body>"
        "</html>"
    )


_PREBUILT_PAGES: dict[tuple[CallbackKind, CallbackLang], str] = {
    key: _build_html(key[1], copy) for key, copy in _COPY.items()
}


def choose_callback_lang(accept_language: str | None) -> CallbackLang:
    """Pick `'zh'` or `'en'` from an HTTP `Accept-Language` header (RFC 9110 q-values)."""
    if not accept_language or not isinstance(accept_language, str):
        return "en"
    best: dict[CallbackLang, tuple[float, int]] = {}
    for index, raw_part in enumerate(accept_language.split(",")):
        part = raw_part.strip()
        if not part:
            continue
        segments = [seg.strip() for seg in part.split(";")]
        tag = segments[0].lower()
        if not tag:
            continue
        lang: CallbackLang | None = None
        if tag == "zh" or tag.startswith("zh-"):
            lang = "zh"
        elif tag == "en" or tag.startswith("en-"):
            lang = "en"
        if lang is None:
            continue
        q = 1.0
        invalid_q = False
        for param in segments[1:]:
            if "=" not in param:
                continue
            k, v = param.split("=", 1)
            if k.strip().lower() == "q":
                try:
                    parsed = float(v.strip())
                except ValueError:
                    invalid_q = True
                    break
                if not math.isfinite(parsed) or parsed < 0.0 or parsed > 1.0:
                    invalid_q = True
                    break
                q = parsed
        if invalid_q:
            continue
        prev = best.get(lang)
        # Keep the highest explicit q-value per language; q=0 explicitly disallows a language
        # only when no higher-q entry for the same language family appears.
        if prev is None or q > prev[0]:
            best[lang] = (q, index)
    zh_score = best.get("zh")
    en_score = best.get("en")
    if zh_score is None or zh_score[0] <= 0.0:
        return "en"
    if en_score is None or en_score[0] <= 0.0:
        return "zh"
    if zh_score[0] > en_score[0]:
        return "zh"
    if en_score[0] > zh_score[0]:
        return "en"
    return "zh" if zh_score[1] < en_score[1] else "en"


def render_callback_page(kind: CallbackKind, *, accept_language: str | None = None) -> str:
    """Return the pre-rendered static HTML page for `kind` and the browser's preferred language."""
    lang = choose_callback_lang(accept_language)
    return _PREBUILT_PAGES[(kind, lang)]
