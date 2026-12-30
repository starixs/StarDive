# StarDive Official Website (`stardive.ai` & `stardive.cc`)

Zero-build, static bilingual website and download hub for [StarDive](https://github.com/starixs/StarDive).

## Structure

- `index.html` — Responsive homepage with live Keynote voice demo, 6-step chapter-synced Notes workflow video, native architecture overview, competitor comparison (`OpenAI Skydive` / `Freefall`), and interactive FAQ.
- `download/index.html` — Standalone download page with OS auto-detection, **Official Signed Installers** vs. **Open-Source / Source Build (No Raixis Login)** switcher, live `stardive-update.json` manifest refresh (with verified static fallback), one-click SHA-256 copy, and 6 distinct verification/manifest links.
- `assets/js/i18n.js` — Bilingual EN / ZH copy dictionary and dual-domain defaults.

## Dual-Domain Behavior

The same static bundle serves both domains automatically based on `window.location.hostname`:

| Domain | Default Language | Primary Download Source | Community & Footer |
| --- | --- | --- | --- |
| **`stardive.ai`** (Global) | English (`en`) | GitHub Releases (with China OSS fallback link) | GitHub Discussions / Issues, global footer |
| **`stardive.cc`** (China) | Simplified Chinese (`zh`) | Aliyun OSS Hangzhou mirror (with GitHub fallback link) | WeChat & QQ group QR switcher, China ICP & filing bar |

Visitors can toggle `EN / 中文` at any time in the top bar. For local testing of both domain behaviors, append `?domain=ai` or `?domain=cc` (or `?lang=en` / `?lang=zh`).

## Local Preview

```bash
python3 -m http.server 8765 --directory website
```

Open:
- Global EN preview: `http://127.0.0.1:8765/?domain=ai` & `http://127.0.0.1:8765/download/?domain=ai`
- China ZH preview: `http://127.0.0.1:8765/?domain=cc` & `http://127.0.0.1:8765/download/?domain=cc`

## Deployment

- **`stardive.ai` (Cloudflare Pages)**: Connect `starixs/StarDive`, set build output directory to `website`, build command empty, bind custom domain `stardive.ai` + `www.stardive.ai`.
- **`stardive.cc` (Aliyun OSS + CDN / ESA)**: Upload the `website/` directory to the static hosting bucket and point `stardive.cc` (with ICP filing already matched to `北京智码星图科技有限公司`).
