# StarDive Official Website (`stardive.ai` & `stardive.cc`)

Zero-build, self-contained bilingual static site hosted on Cloudflare Workers Static Assets (`website/`).

## Pages

- `index.html` — Responsive homepage with live Keynote voice demo, 6-step chapter-synced Notes workflow video, native architecture bento, manual vs. StarDive workflow comparison, and interactive FAQ.
- `product/index.html` — StarDive Product Tour: four work modes (Point, Preview, Background, Foreground), multi-turn photo album demo, and pre-start FAQ.
  - `product/mode/index.html` — Full-screen interactive four-mode demo with synchronized canvas animation and spoken voice track.
  - `product/album/index.html` — Full-screen interactive 5-step photo album walkthrough (desktop 16:9 and mobile 27:32 layouts).
- `opensource/index.html` — StarDive Open Source overview: live repository metrics, four developer commitments, 3-tab interactive walkthrough, Open-Source vs. Official release comparison, safe execution preview, model & voice ecosystem, system architecture, and expandable platform guides.
- `download/index.html` — Signed macOS Apple Silicon & Windows x64 download hub with live GitHub Releases sync, Aliyun OSS China mirror routing, SHA-256 copy controls, Ed25519 manifest links, and expandable Homebrew / login-free source build / MCP drawer.
- `_redirects` — Clean URL redirects (`/en`, `/zh`, `/downloads`, `/product.html`, `/opensource.html`, `/mode`, `/album`).

## Dual-Domain Behavior

- **`stardive.ai` (Global)**: defaults to English, GitHub Releases primary downloads, GitHub Discussions community.
- **`stardive.cc` (China)**: defaults to Simplified Chinese, Aliyun OSS Hangzhou primary downloads, WeChat / QQ community QR codes.
- Preview locally with `python3 -m http.server 8787 -d website` and test dual-domain behavior via `?domain=ai` or `?domain=cc`.
