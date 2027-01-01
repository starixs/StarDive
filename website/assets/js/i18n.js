/* StarDive bilingual dictionary & dual-domain configuration
 * - stardive.cc (or ?domain=cc / ?region=cn): China region default (zh, Aliyun OSS primary, WeChat/QQ QR)
 * - stardive.ai (or default): Global region default (en, GitHub Releases primary, GitHub Discussions)
 */
window.STARDIVE_CONFIG = {
  repo: "starixs/StarDive",
  repoUrl: "https://github.com/starixs/StarDive",
  releasesUrl: "https://github.com/starixs/StarDive/releases",
  discussionsUrl: "https://github.com/starixs/StarDive/discussions",
  issuesUrl: "https://github.com/starixs/StarDive/issues",
  ossBase: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive",
  defaults: {
    mac: {
      version: "0.0.32",
      tag: "v0.0.32",
      published: "2026-12-30",
      name: "StarDive-macOS.dmg",
      sizeBytes: 249859196,
      sha256: "90724b8808be5c03d83e0f415e1552afa6c0b0f38211a788484e2780c256b960",
      teamId: "2AR7MGAGB6",
      ossUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/StarDive-macOS.dmg",
      githubUrl: "https://github.com/starixs/StarDive/releases/download/v0.0.32/StarDive-macOS.dmg",
      manifestUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/stardive-update.json",
      sigUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/stardive-update.json.sig",
      sumsUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/SHA256SUMS"
    },
    win: {
      version: "0.0.34",
      tag: "vwindows-0.0.34",
      published: "2027-01-01",
      name: "StarDive-windows-x64.exe",
      sizeBytes: 225053336,
      sha256: "b5522b89ccbddaf88e0a3a72b83f6f3b35dfc262595a46d7472b0613c58d2e06",
      publisher: "Beijing Starixs Technology Co., Ltd",
      ossUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/windows/StarDive-windows-x64.exe",
      githubUrl: "https://github.com/starixs/StarDive/releases/download/vwindows-0.0.34/StarDive-windows-x64.exe",
      manifestUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/windows/stardive-update.json",
      sigUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/windows/stardive-update.json.sig",
      sumsUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/windows/SHA256SUMS"
    }
  },
  chapters: [2.0, 7.2, 11.6, 16.6, 22.0, 28.6]
};

window.STARDIVE_I18N = {
  en: {
    metaHomeTitle: "StarDive — Native Voice & Screen Desktop AI Assistant for macOS & Windows",
    metaHomeDesc: "Control macOS and Windows with voice or text. Native background AX/UIA execution without hijacking your mouse, Agent Island, local perception, Ollama & MCP.",
    metaProductTitle: "StarDive Product Tour — Four Work Modes & Interactive Voice Demos",
    metaProductDesc: "Explore how StarDive guides, dry-runs, and executes tasks across macOS and Windows with live voice mode walkthroughs and real photo album demos.",
    metaOsTitle: "StarDive Open Source — Architecture, Source Builds, Models & Community",
    metaOsDesc: "Inspect StarDive's fully public codebase, login-free source builds, model and voice ecosystem, system architecture, and developer guides.",
    metaDlTitle: "Download StarDive — macOS & Windows Desktop Installers & Open-Source Build",
    metaDlDesc: "Download signed StarDive installers for macOS Apple Silicon and Windows 10/11 x64, verify SHA-256 checksums, or build the login-free open-source edition.",

    navHome: "Overview",
    navProduct: "Product",
    navDemos: "Workflow",
    navOpenSource: "Open Source",
    navCapabilities: "Capabilities",
    navCompare: "Comparison",
    navFaq: "FAQ",
    navDownload: "Download",
    navCompany: "Starixs",
    langSwitch: "中文",
    ghStarLabel: "Star",

    /* Homepage */
    heroPill: "macOS v0.0.32 · Windows v0.0.34 · Open Source",
    heroTitle: "Control your desktop with one sentence.",
    heroSub: "Share the window for your current task and ask StarDive by voice or text. It points out controls, explains steps, or executes in the background without hijacking your cursor.",
    heroPrimaryDefault: "Download StarDive",
    heroPrimaryMac: "Download for macOS",
    heroPrimaryWin: "Download for Windows",
    heroSecondary: "Explore Product Tour",
    heroPlayBtn: "Play Keynote Demo (20s)",
    heroCaptionLead: "Voice-Controlled Keynote:",
    heroCaptionText: "“Move the aurora slide to the front” → “Change title to Chasing the Light, then play”",

    wfTitle: "From shared window to finished task",
    wfDesc: "Click any step to jump straight to that moment in the 38-second Notes checklist demo. You control the shared screen, execution mode, and can stop anytime.",
    wfPlayBtn: "Play 6-Step Demo (38s)",
    wfStepPrefix: "Step",
    steps: [
      { title: "Launch StarDive", desc: "Start from the menu bar or shortcut with optional voiceprint lock." },
      { title: "Pick One Shared Screen", desc: "Strict single-screen isolation keeps every other monitor private." },
      { title: "Speak or Type", desc: "Issue commands in English or Mandarin; microphone is always optional." },
      { title: "Choose Your Permission Level", desc: "Let StarDive point the way, run silently via native AX/UIA, or authorize foreground control." },
      { title: "Track Live Progress", desc: "Watch real-time feedback and micro-widgets inside Agent Island." },
      { title: "Follow Up or Stop Instantly", desc: "Interrupt verbally, click Stop on the island, or press Esc twice from anywhere." }
    ],

    capTitle: "Engineered native, not bolted on",
    capDesc: "Swift 6 + Metal on macOS, Rust + Tauri 2 + D3D11 on Windows, and an open Python brain you can inspect and extend.",
    cap1Title: "Background AX/UIA & Floating Agent Island",
    cap1Text: "StarDive acts directly on macOS Accessibility and Windows UI Automation controls so your hands stay free. Native 60fps A2UI micro-widgets display timers, checklists, and structured cards without blocking your workflow.",
    cap2Title: "Local FastBrain & Strict Single-Screen Isolation",
    cap2Text: "On-device Swift Metal 32×32 (macOS) and D3D11 30fps (Windows) perception detects screen changes in milliseconds. Only the single screen you authorize is visible, while stealth overlays never pollute screenshots.",
    cap2Metric1: "Streaming DSL fast path",
    cap2Metric2: "macOS Metal ROI grid",
    cap2Metric3: "Windows D3D11 capture",
    cap2Metric4: "Instant hardware halt",
    cap2Chip1: "Strict Single-Screen Isolation",
    cap2Chip4: "10s Voiceprint Lock",
    cap3Title: "Auditable History & Encrypted Local Memory",
    cap3Text: "Every voice command, target application, and executed action is recorded locally with 4-table SQLite encryption. Review or revoke permissions whenever you want.",
    cap4Title: "Zero Model Lock-In & 11 stdio MCP Tools",
    cap4Text: "Source builds include zero proprietary account gates. Bring your own API keys, run local Ollama / LM Studio / vLLM, use on-device Qwen3-ASR / SenseVoice / Whisper, or wire external coding agents directly via stardive mcp.",

    /* Home Section 4: Designer's Manual vs StarDive Comparison */
    cmpEyebrow: "Workflow Comparison",
    cmpTitle: "Manual steps vs. StarDive assistance",
    cmpDesc: "Inside the same window, you can always work manually or let StarDive guide and execute on your behalf.",
    cmpColStage: "Stage",
    cmpColManual: "Manual",
    cmpColSd: "With StarDive",
    cmpRows: [
      ["State your goal", "Decide each step yourself", "Speak or type the outcome you want"],
      ["Select window", "Switch across apps manually", "Share only the screen or window for the current task"],
      ["Find controls", "Scan menus and panels item by item", "Points out exact buttons and explains next steps on screen"],
      ["Click & type", "Operate mouse and keyboard yourself", "Executes clicks and text input once authorized"],
      ["Track progress", "Check UI changes manually", "Streams live progress and verifies control states"],
      ["Stop or adjust", "Stop what you're doing directly", "Click Stop on Agent Island, press Esc twice, or speak to interrupt"]
    ],

    archTitle: "One open pipeline from screen perception to action",
    archDesc: "Every boundary — capture, planning, safety gate, and platform execution — is auditable in the repository.",
    archDoc1: "Product Tour",
    archDoc2: "Open Source Overview",
    archDoc3: "MCP Integration Guide",
    archDoc4: "Security & Privacy",

    faqTitle: "Frequently asked questions",
    faqDesc: "Direct answers on privacy, controls, supported systems, and open-source builds.",
    faqs: [
      {
        q: "Do I have to keep my microphone on?",
        a: "No. You can type commands via the global shortcut at any time. Voice is completely optional, supports push-to-talk or continuous conversation, and automatically stops recording when your screen locks."
      },
      {
        q: "What can StarDive see on my computer?",
        a: "StarDive enforces strict single-screen isolation: you explicitly pick one display to share, and all other screens stay completely off-limits. StarDive's own stealth overlay is excluded from screen capture."
      },
      {
        q: "How do I stop an action immediately?",
        a: "Press Esc twice from anywhere to halt execution immediately, click Stop inside Agent Island, or interrupt verbally during continuous voice sessions."
      },
      {
        q: "What is the difference between Background mode and Drive mode?",
        a: "Background mode (default) operates target apps through native macOS AX / Windows UIA without moving your cursor. Drive mode uses foreground mouse and keyboard only when you explicitly choose it — Background never silently escalates to foreground."
      },
      {
        q: "How do the Official Installer and Open-Source Build differ?",
        a: "The Official Installer signs in with a Raixis account for turnkey Doubao & Qwen real-time voice. The Open-Source / Developer build removes the Raixis login entry completely and runs directly on your own API keys, local Ollama/vLLM, and on-device speech models."
      },
      {
        q: "Which operating systems are supported?",
        a: "macOS 14+ on Apple Silicon and Windows 10/11 x64 (WebView2) ship with full native desktop apps; Linux is available via CLI preview. Intel Mac support is scheduled for January 2027."
      }
    ],

    ctaTitle: "Ready to hand routine clicks to StarDive?",
    ctaDesc: "Download the signed macOS or Windows installer, or build the login-free open-source edition in minutes.",
    ctaPrimary: "Go to Download Page",
    ctaSecondary: "Explore Open Source",

    footerTagline: "Open-source voice & screen desktop AI agent for macOS and Windows. Built by Starixs.",
    footerColProduct: "Product",
    footerColOpenSource: "Open Source",
    footerColResources: "Company & Docs",
    footerLinkReleases: "GitHub Releases",
    footerLinkDiscussions: "GitHub Discussions",
    footerLinkIssues: "Report an Issue",
    footerLinkLicense: "License (NOTICE.md)",
    footerLinkSecurity: "Security Policy",
    footerLinkMcp: "MCP Clients",
    footerLinkRaixis: "Raixis AI",
    footerLinkAbout: "About Starixs",
    footerLinkSolutions: "AI Research Solutions",
    footerCopyrightGlobal: "© 2026 Starixs. Source code publicly available under PolyForm NC + MIT (see NOTICE.md).",
    footerCopyrightCn: "© 2026 北京智码星图科技有限公司 (Starixs). All rights reserved.",

    /* Product Tour Page (/product/) */
    prodEyebrow: "Doubao Seed · Qwen · BYOK & Ollama",
    prodHeroTitle: "StarDive",
    prodHeroLead: "Control Mac and Windows with voice",
    prodHeroDesc: "“Where is the search box?” StarDive points it out inside your shared window. Ask what to do next, or authorize it to click buttons and enter text for you.",
    prodBtnMac: "Download for Mac",
    prodBtnWin: "Download for Windows",
    prodHeroMeta: "macOS 14+ (Apple Silicon) · Windows x64",
    prodHeroInstallLink: "Installation guide",
    prodSubModes: "Work Modes",
    prodSubAlbum: "Album Demo",
    prodSubFaq: "Before You Start",
    prodSubInstall: "Install",

    prodStep1Eyebrow: "Step 1 · Work Modes",
    prodStep1Title: "How it executes is up to you",
    prodStep1Desc: "With the exact same voice instruction, switching modes changes who holds mouse and keyboard control.",
    prodModes: [
      {
        num: "1",
        title: "1. Point",
        lead: "Highlight controls visually",
        desc: "StarDive marks where the target control lives while leaving every click decision to you."
      },
      {
        num: "2",
        title: "2. Preview",
        lead: "Dry-run the action sequence",
        desc: "StarDive walks through the planned steps on screen without sending real mouse or keyboard events."
      },
      {
        num: "3",
        title: "3. Background",
        lead: "Execute silently in the background",
        desc: "Operates shared apps via Accessibility or directed events while your real mouse stays free."
      },
      {
        num: "4",
        title: "4. Foreground",
        lead: "Take over real mouse & keyboard",
        desc: "Once authorized, StarDive drives the active window directly while you remain ready to take back control anytime."
      }
    ],
    prodModeCta: "See how one sentence becomes a click",

    prodStep2Eyebrow: "Step 2 · Multi-Turn Observation",
    prodStep2Title: "Open the second photo",
    prodStep2Desc: "StarDive filters 3 Hangzhou photos out of 5. Say “open the second photo” to open West Lake Sunset, then favorite it and verify in Favorites.",
    prodAlbumNote: "Operates the Mac demo photo album using spoken commands and verifies each step against live UI control state.",
    prodAlbumCta: "Inspect frame by frame & timings",
    prodAlbumSlides: [
      "Step 1/5 — Ask how many photos are in the album (5 photos detected)",
      "Step 2/5 — Filter Hangzhou photos (3 matched)",
      "Step 3/5 — Say “open the second photo” to open West Lake Sunset",
      "Step 4/5 — Add West Lake Sunset to Favorites",
      "Step 5/5 — Switch to Favorites and verify the saved photo"
    ],

    prodStep3Eyebrow: "Step 3 · FAQ",
    prodStep3Title: "Before you start",
    prodStep3Desc: "Try one sentence in a test window, confirm your sharing scope, then decide whether to enable your microphone.",
    prodFaqs: [
      {
        q: "Do I need a ChatGPT subscription to use StarDive?",
        a: "No. Official desktop installers (macOS v0.0.32, Windows v0.0.34) use a Raixis account with credits. When built from source, StarDive runs directly on your own API keys or local Ollama with no Raixis account required."
      },
      {
        q: "Screen Recording is enabled on Mac — why am I still prompted?",
        a: "macOS can keep stale permission entries from earlier builds. Click Check Screen Recording in Agent Island, remove the old entry in System Settings, re-add StarDive from Applications, and restart."
      },
      {
        q: "How do Background and Foreground execution differ?",
        a: "Background mode uses native macOS AX / Windows UIA without taking over your cursor. Foreground mode uses real mouse and keyboard only when you explicitly switch to it, and Background never silently escalates."
      },
      {
        q: "Can I limit sharing to a single app or screen?",
        a: "Yes. Open sharing settings, pick the specific screen or app scope you want to authorize, and verify the highlighted boundary before issuing commands."
      },
      {
        q: "How do I interrupt if I change my mind mid-sentence?",
        a: "In continuous voice mode you can speak directly to correct or redirect. To stop immediately from anywhere, click Stop on the floating bar or press Esc twice."
      },
      {
        q: "Is the source code public? Can I use it commercially?",
        a: "All source code is public on GitHub. Historical commits inherited under MIT remain MIT-licensed; Starixs additions are licensed under PolyForm Noncommercial 1.0.0 — commercial use requires written permission (see NOTICE.md)."
      },
      {
        q: "How can I check compatibility for older Macs?",
        a: "Current official macOS installers require Apple Silicon and macOS 14 or newer. Intel Mac support is planned for January 2027; check About This Mac against the release notes on GitHub."
      }
    ],
    prodInstallCta: "View installation & permission setup",

    /* Open Source Page (/opensource/) */
    osHeroBadge: "Public Repository · starixs/StarDive",
    osHeroTitle: "StarDive Open Source",
    osHeroSub: "Every line of StarDive's desktop agent, perception layer, protocol, and safety gates is publicly auditable on GitHub — build it login-free with your own models or contribute upstream.",
    osBtnRepo: "Browse GitHub Repository",
    osBtnDownload: "Download Desktop App",
    osBtnDiscussions: "GitHub Discussions",
    osStatStars: "GitHub Stars",
    osStatForks: "Forks",
    osStatMac: "macOS Latest",
    osStatWin: "Windows Latest",
    osStatLicense: "License",
    osSettingsCap: "StarDive General & Shortcuts settings — switch models, sharing scope, execution mode, and double-Esc stop.",

    osPledgeTitle: "Four commitments to developers",
    osPledges: [
      { title: "1. Permanently Public Source", desc: "All StarDive repository source code remains openly inspectable." },
      { title: "2. Sustained Maintenance", desc: "Dedicated engineering investment for updates, fixes, and platform reliability." },
      { title: "3. Careful Review of Every PR", desc: "Timely feedback and active merging of valuable community contributions." },
      { title: "4. Broad Model & Voice Support", desc: "Continuous improvements for multilingual ASR, screen perception, and reliable execution." }
    ],
    osFeedbackTitle: "Feedback & Contributions",
    osFeedbackDesc: "Report installation issues, share voice recognition edge cases, or open a PR to add new model adapters and platform improvements.",
    osFeedbackContrib: "Contributing Guide",
    osFeedbackIssues: "View Issues",
    osFeedbackPr: "Open Pull Requests",

    osTourTitle: "From one sentence to desktop action",
    osTourTabs: [
      {
        num: "01",
        label: "Voice Command",
        title: "Speak naturally to trigger tasks",
        desc: "Press the global shortcut to summon Agent Island and state your goal. Switch between Background and Foreground modes, interrupt anytime in continuous voice, and rely on automatic mic stop when your screen locks."
      },
      {
        num: "02",
        label: "Scope & Safety",
        title: "Confirm sharing boundaries and permissions",
        desc: "Share a single screen while every other monitor remains strictly isolated. Audit every command and approved step in Task History, intercept uncertain commands automatically, and press Esc twice to take back control instantly."
      },
      {
        num: "03",
        label: "Model Choice",
        title: "Choose the AI models that fit your setup",
        desc: "Official installers work out of the box with a Raixis account. Source builds run purely on your own cloud API keys, custom endpoints, local Ollama / vLLM, or Codex CLI with zero Raixis sign-in."
      }
    ],

    osEdTitle: "Open-Source Source Build vs. Official Release",
    osEdDesc: "Both editions share the exact same core codebase. Source builds are login-free with full model choice; official signed releases work out of the box.",
    osEdColDim: "Dimension",
    osEdColOss: "Open-Source Build (From Source)",
    osEdColOff: "Official Release (Signed Installer)",
    osEdRows: [
      ["Account / Sign-in", "No login required (zero Raixis login entry)", "Sign in with a Raixis account"],
      ["Cloud Models", "Bring your own keys: Volcengine Ark, Qwen, DeepSeek, OpenAI, Gemini, OpenRouter (custom model ID & Base URL)", "Turnkey cloud models routed via Raixis without configuring multiple keys"],
      ["Local Inference", "Native Ollama / LM Studio / llama-server / vLLM, OpenAI-compatible /v1 (keyless optional), Codex CLI", "Cloud-planned via Raixis with zero local GPU setup"],
      ["Billing", "Direct provider rates for cloud APIs; free for local models", "Raixis account credits"],
      ["Voice Pipeline", "BYOK streaming/utterance ASR, local Qwen3-ASR / SenseVoice / Whisper, or text-only", "Built-in Doubao & Qwen real-time audio/video"]
    ],

    osWorkTitle: "How StarDive executes safely",
    osWorkDesc: "Background mode is the default so your hands stay on your work; foreground control always requires explicit selection.",
    osWorkColMode: "Mode",
    osWorkColPrompt: "Example Prompt",
    osWorkColExec: "Execution Channel",
    osWorkColMouse: "Mouse & Keyboard",
    osWorkColStop: "Stop / Takeover",
    osWorkRows: [
      ["Background", "“Type apples in the search box and search.”", "Native macOS AX / Windows UIA or directed process events", "Free — keep working normally", "Halts on focus mismatch, scope change, or ambiguous target"],
      ["Foreground", "“Click Search once.”", "Requires explicit foreground toggle", "Uses active cursor & keyboard", "Move mouse or press Esc twice to take over anytime"]
    ],
    osWorkTip: "First-time tip: pick a non-sensitive screen to share. Start in Background mode so your cursor stays free, and press Esc twice anytime to halt both actions and audio.",
    osWorkPlay: "Play execution preview",
    osWorkPause: "Pause execution preview",

    osEcoTitle: "Model & Voice Ecosystem",
    osEcoDesc: "Zero vendor lock-in across cloud providers, local inference engines, offline speech models, and MCP clients.",

    osArchTitle: "System Architecture",
    osArchDesc: "The native client handles low-latency screen perception, full-duplex voice arbitration, and a 5-point FinalReviewGate, dispatching verified actions to native macOS, Windows, and Linux executors.",

    osGuideTitle: "Install & Developer Guides",
    osGuideDesc: "Cross-platform installation paths and quick technical references.",
    osPlatColPlat: "Platform",
    osPlatColWay: "Install Options",
    osPlatColNotes: "Scope & Notes",
    osPlatRows: [
      ["macOS 14+ (Apple Silicon)", "Signed DMG · Homebrew · Shell Script · Source", "Menu bar, Agent Island, live voice, single-screen isolation, Background/Foreground native control. Intel Mac planned Jan 2027."],
      ["Windows 10 / 11 x64", "Signed EXE · GitHub Releases · Source", "Floating voice bar, 3-step onboarding, 10s voiceprint lock, Background & Foreground modes."],
      ["Windows CLI (MSI)", "stardive-windows.exe (MSI)", "Terminal entry without voice overlay; single-screen Background & Foreground execution."]
    ],
    osAccordions: [
      {
        q: "macOS: Homebrew, One-Line Script & Source Build",
        body: "Install the signed official app with Homebrew (`brew install --cask starixs/tap/stardive`) or build the login-free open-source edition locally with `STARDIVE_EDITION=opensource make app` (requires Xcode Command Line Tools and Python 3.11+).",
        code: "git clone https://github.com/starixs/StarDive.git\ncd StarDive\nSTARDIVE_EDITION=opensource make app"
      },
      {
        q: "Windows (10 / 11 x64): Three-Step Onboarding",
        body: "Download the signed EXE from the Download page or GitHub Releases, verify publisher Beijing Starixs Technology Co., Ltd, and follow the 3-step setup to pick your model, voiceprint, and shared screen.",
        linkText: "Read Windows Desktop Guide ↗",
        linkHref: "https://github.com/starixs/StarDive/blob/main/clients/windows-app/README.md"
      },
      {
        q: "Live Voice Channels, Offline ASR & Single-Screen Isolation",
        body: "Use your own API key for real-time or per-utterance voice, run local Qwen3-ASR / SenseVoice / Whisper completely offline, or type instructions without opening the microphone. StarDive only sees the single screen you share."
      },
      {
        q: "Try Playing 2048 with Voice on macOS",
        body: "See the real-world walkthrough showing multi-turn voice perception and keyboard dispatch in the repository README.",
        linkText: "Open Repository Walkthrough ↗",
        linkHref: "https://github.com/starixs/StarDive/blob/main/README.md"
      },
      {
        q: "Connect External Coding Agents via MCP (11 stdio Tools)",
        body: "Expose 11 screen-scoped stdio MCP tools to external coding agents while enforcing strict single-screen isolation and double-Esc emergency halt.",
        code: "stardive mcp",
        linkText: "Read MCP-CLIENTS.md ↗",
        linkHref: "https://github.com/starixs/StarDive/blob/main/MCP-CLIENTS.md"
      },
      {
        q: "Developer Tools, Benchmarks & Offline Verification",
        body: "Run offline pytest, Swift FreefallClientTests, protocol parity checks, and latency benchmarks directly from the repository.",
        linkText: "Browse docs/ & BENCHMARKS.md ↗",
        linkHref: "https://github.com/starixs/StarDive/blob/main/BENCHMARKS.md"
      }
    ],

    osLicenseTitle: "License & Provenance",
    osLicenseDesc: "Original StarDive additions and modifications by Starixs are licensed under PolyForm Noncommercial 1.0.0; prior upstream historical commits remain under MIT. See NOTICE.md for full scope and commercial licensing details.",
    osLicenseBtn: "Read NOTICE.md ↗",
    osCommTitle: "Community & Contributors",
    osCommDesc: "Join GitHub Discussions, report issues, or scan the community QR code to connect with maintainers and contributors.",

    /* Download Page */
    dlHeroTitle: "Download StarDive",
    dlHeroDesc: "Control your desktop with voice or text. Source code is fully public, with native support for macOS and Windows.",
    dlShareBtn: "Share Download Page",
    dlIntroBtn: "View Product Tour",
    dlGithubBtn: "GitHub Repository",
    dlSectionHeading: "Built for macOS and Windows. Ready out of the box.",
    dlInstallTitle: "Installation",
    dlRecommended: "Recommended for your device",
    dlMacReq: "macOS 14+ · Apple Silicon (Intel Mac Jan 2027)",
    dlMacBadge: "Apple Signed & Notarized · In-App Updates",
    dlMacBtnGlobal: "Download macOS (.dmg)",
    dlMacBtnCn: "Download macOS (.dmg)",
    dlMacAltGlobal: "China OSS Mirror",
    dlMacAltCn: "GitHub Mirror",
    dlMacSteps: [
      "1. Open the .dmg image and drag StarDive.app into your Applications folder.",
      "2. Launch StarDive from Applications, sign in to Raixis, pick your single shared screen, and allow Screen Recording, Accessibility, and Microphone as needed.",
      "3. Already installed? Choose Check for Updates… in the StarDive menu bar."
    ],
    dlWinReq: "Windows 10 / 11 x64",
    dlWinBadge: "Signed Desktop Assistant · Optional Daily Update Checks",
    dlWinBtnGlobal: "Download Windows (.exe)",
    dlWinBtnCn: "Download Windows (.exe)",
    dlWinAltGlobal: "China OSS Mirror",
    dlWinAltCn: "GitHub Mirror",
    dlWinCliLink: "CLI / MSI",
    dlWinSteps: [
      "1. Run the EXE, verify the publisher is Beijing Starixs Technology Co., Ltd, and choose an installation folder.",
      "2. Open StarDive after installation and configure your model and single-screen sharing scope.",
      "3. In General & Shortcuts → General → Startup and updates, check manually or enable daily checks. Downloads require your confirmation."
    ],
    ossDrawerToggle: "Show Homebrew, source build & MCP commands ↓",
    ossDrawerHide: "Hide build commands ↑",
    dlReleasedPrefix: "Released",
    dlCopySha: "Copy SHA-256",
    dlCopied: "Copied!",
    dlShareCopied: "Download page URL copied to clipboard",

    ossTitle: "Open-Source & Developer Build (Zero Raixis Login)",
    ossDesc: "Compile from source with STARDIVE_EDITION=opensource (default). No Raixis login screen — configure your own API keys, local Ollama / vLLM, on-device ASR, and 11 stdio MCP tools.",
    ossBrewTitle: "macOS Homebrew Cask",
    ossCurlTitle: "macOS Quick Install Script",
    ossSourceTitle: "Build Login-Free Edition from Source",
    ossMcpTitle: "Connect External Agents via MCP",
    copyCmd: "Copy",

    trustManifestTitle: "Checksums & Signed Update Manifests",
    trustManifestDesc: "Verify downloaded installers with SHA-256 and Ed25519 update manifests published directly alongside each release.",
    trustDevTitle: "Build from source",
    trustDevDesc: "Source builds use your own API key, a custom OpenAI-compatible endpoint, or local Ollama, with no Raixis sign-in required or included.",
    trustDevBtn: "Browse starixs/StarDive",
    trustCommTitleEn: "Community & Feedback",
    trustCommDescEn: "Ask questions, share workflows, or request model adapters in GitHub Discussions and Issues.",
    trustCommTitleZh: "StarDive 交流与反馈群",
    trustCommDescZh: "扫码进群反馈安装、模型适配与使用建议，或在 GitHub Discussions 交流。",
    trustQrWechat: "WeChat Group",
    trustQrQq: "QQ Group",
    trustToggleQr: "Show WeChat / QQ QR"
  },

  zh: {
    metaHomeTitle: "StarDive — 开源原生语音桌面 AI 助手（macOS & Windows）",
    metaHomeDesc: "用语音或文字控制 macOS 与 Windows 的原生开源桌面助手。后台 AX/UIA 不抢鼠标，随行灵动岛 A2UI，端侧低延迟感知，全模型与 Ollama/MCP 自由接入。",
    metaProductTitle: "StarDive 产品介绍 — 四种工作模式与实拍语音演示",
    metaProductDesc: "深入了解 StarDive 指示、预演、后台、前台四种工作模式，体验真实语音指令演示与 5 步相册操作演练。",
    metaOsTitle: "StarDive 开源项目 — 架构、源码构建、模型生态与社区",
    metaOsDesc: "了解 StarDive 全部公开的开源代码、免登录源码构建、模型与语音生态、系统架构及开发者进阶指南。",
    metaDlTitle: "下载 StarDive — macOS & Windows 桌面安装包与开源构建",
    metaDlDesc: "下载已签名的 macOS Apple 芯片与 Windows 10/11 x64 安装包，核对 SHA-256 校验值，或直接从源码构建免登录开源版。",

    navHome: "首页",
    navProduct: "产品介绍",
    navDemos: "工作流",
    navOpenSource: "开源项目",
    navCapabilities: "核心能力",
    navCompare: "使用对比",
    navFaq: "常见问题",
    navDownload: "下载 StarDive",
    navCompany: "北京智码星图科技有限公司",
    langSwitch: "EN",
    ghStarLabel: "Star",

    /* Homepage */
    heroPill: "Mac v0.0.32 · Win v0.0.34 · 源码全部公开",
    heroTitle: "用语音或文字，让电脑帮你把活干完。",
    heroSub: "共享当前任务的应用窗口后，StarDive 可以指出按钮、解释操作步骤，也可以在您授权后后台静默点击或输入，不抢鼠标、模型全开放。",
    heroPrimaryDefault: "下载 StarDive",
    heroPrimaryMac: "下载 macOS 版",
    heroPrimaryWin: "下载 Windows 版",
    heroSecondary: "查看产品介绍",
    heroPlayBtn: "播放 Keynote 声控演示（20 秒）",
    heroCaptionLead: "语音操控 Keynote：",
    heroCaptionText: "“把极光那一页移到最前面” → “标题改成「追光之旅」，然后播放”",

    wfTitle: "从共享窗口到完成任务",
    wfDesc: "点击右侧任意步骤，即可精准跳转 38 秒备忘录整理演示的对应节点。共享屏幕范围、执行模式与急停权力始终在你手里。",
    wfPlayBtn: "播放六步流程演示（38 秒）",
    wfStepPrefix: "第",
    steps: [
      { title: "打开客户端", desc: "按提示启动并设置所需权限，可选 10 秒声纹锁防误触。" },
      { title: "共享任务窗口", desc: "单屏严格隔离，只共享本次任务用到的应用画面。" },
      { title: "用语音或文字下指令", desc: "支持中英文连续对话，也可纯文字输入，不开麦也能用。" },
      { title: "自行决定操作权限", desc: "可只让它指路或预演，也可授权后台静默执行或前台接管。" },
      { title: "随行灵动岛看进度", desc: "执行状态与原生 A2UI 小组件实时呈现，必要时随时补充。" },
      { title: "随时补充或双击 Esc 叫停", desc: "连续语音模式可直接说「停一下」，任意界面连按两次 Esc 立即停手。" }
    ],

    capTitle: "看见窗口变化，听懂你的指令",
    capDesc: "macOS 采用 Swift 6 + Metal，Windows 采用 Rust + Tauri 2 + D3D11，搭配完全透明可审阅的开源 Python 规划大脑。",
    cap1Title: "原生后台 AX/UIA 不抢鼠标 · 随行灵动岛与 A2UI",
    cap1Text: "默认后台模式通过 macOS Accessibility 与 Windows UI Automation 直接驱动应用控件，你手头工作不受打断。随行灵动岛内置 60fps 原生 A2UI 微组件（倒计时、核对清单、结构化卡片），信息一目了然。",
    cap2Title: "端侧快脑低延迟感知 · 单屏严格隔离",
    cap2Text: "Swift Metal 32×32（Mac）与 D3D11 30fps（Win）毫秒级捕捉界面变化。仅能访问你显式选中的单块屏幕，其余屏幕全程严格隔离，隐私浮层自动隐身不入镜。",
    cap2Metric1: "流式 DSL 快速通道",
    cap2Metric2: "macOS Metal 网格感知",
    cap2Metric3: "Windows D3D11 采集",
    cap2Metric4: "任意界面物理急停",
    cap2Chip1: "单屏严格隔离",
    cap2Chip4: "10 秒声纹锁",
    cap3Title: "全量操作留痕 · 四表本地加密记忆",
    cap3Text: "每一次语音指令、目标应用与执行步骤均清晰归档，本地 SQLite 四表加密存储。随时回查任务历史或收回授权。",
    cap4Title: "零模型锁定 · 11 个标准 stdio MCP 工具",
    cap4Text: "开源源码构建彻底不含锐识登录入口。自由接入自有 API Key、本机 Ollama / LM Studio / vLLM、离线 Qwen3-ASR / SenseVoice / Whisper，或通过 stardive mcp 接入外部智能体。",

    /* Home Section 4: Designer's Manual vs StarDive Comparison */
    cmpEyebrow: "使用对比",
    cmpTitle: "手动操作与 StarDive 协助",
    cmpDesc: "同一个窗口里，你可以自己操作，也可以让 StarDive 指引或协助执行。",
    cmpColStage: "操作环节",
    cmpColManual: "手动操作",
    cmpColSd: "StarDive",
    cmpRows: [
      ["提出要求", "自己决定要完成的操作", "用语音或文字说明任务"],
      ["选择窗口", "切换到需要操作的应用", "只共享本次任务的应用窗口"],
      ["查找入口", "在界面中逐项查找", "结合画面指出按钮、解释步骤"],
      ["点击与输入", "自己操作键盘和鼠标", "获得授权后执行点击或输入"],
      ["确认进展", "手动核对界面是否变化", "执行期间反馈任务进展"],
      ["停止或调整", "直接停止手上的操作", "可从浮窗停止，连续语音模式可出声打断"]
    ],

    archTitle: "从屏幕感知到指令执行，架构全公开",
    archDesc: "采集、快脑、规划大脑、安全门禁与跨端执行层全部开源，欢迎审阅与共建。",
    archDoc1: "查看产品介绍",
    archDoc2: "浏览开源项目",
    archDoc3: "MCP 客户端接入",
    archDoc4: "安全与隐私边界",

    faqTitle: "StarDive 常见问题",
    faqDesc: "关于隐私边界、麦克风、操作模式、系统支持与开源版本的直接说明。",
    faqs: [
      {
        q: "一定要开麦克风吗？",
        a: "不需要。随时可以按全局快捷键弹出指令框，直接打字下达任务；麦克风完全按需开启，且系统锁屏后会自动停止收音。"
      },
      {
        q: "StarDive 能看到电脑上的哪些内容？",
        a: "客户端采用单屏严格隔离机制：你显式选定要共享的那一块屏幕后，其余屏幕全程严格隔离、不会采集；StarDive 自身浮窗也默认隐身不入截屏。"
      },
      {
        q: "操作途中如何叫停？",
        a: "在任何应用界面连续按两次 Esc 即可立刻中止全部动作；也可以点击随行灵动岛上的「停止」按钮，或在连续语音模式下直接开口打断。"
      },
      {
        q: "前台和后台模式有什么区别？",
        a: "默认后台模式通过 macOS AX / Windows UIA 直接操作应用控件，不抢你的鼠标和键盘；前台模式仅在你显式切换后才接管键鼠，后台绝不会静默切前台。"
      },
      {
        q: "官方预编译安装包和开源自编译版有什么区别？",
        a: "官方签名安装包登录锐识账号即可开箱体验豆包 / 通义实时音视频；源码构建版（默认 opensource）彻底不含锐识登录入口，直接填自有 API Key、接本机 Ollama/vLLM 与离线语音模型。"
      },
      {
        q: "目前支持哪些电脑系统？",
        a: "原生桌面端已支持 macOS 14+（Apple 芯片）与 Windows 10/11 x64（需 WebView2），Linux 提供 CLI 预览版；Intel Mac 适配计划于 2027 年 1 月上线。"
      }
    ],

    ctaTitle: "现在就让 StarDive 接管重复点击",
    ctaDesc: "下载已签名公证的 macOS / Windows 安装包，或几分钟内从源码编译免登录开源版本。",
    ctaPrimary: "前往下载页",
    ctaSecondary: "了解开源项目",

    footerTagline: "开源原生语音桌面 AI 助手（macOS & Windows），由北京智码星图（Starixs）长期维护。",
    footerColProduct: "产品与能力",
    footerColOpenSource: "开源项目",
    footerColResources: "公司与文档",
    footerLinkReleases: "GitHub Releases",
    footerLinkDiscussions: "GitHub Discussions",
    footerLinkIssues: "提交 Issue",
    footerLinkLicense: "开源协议（NOTICE.md）",
    footerLinkSecurity: "安全与隐私说明",
    footerLinkMcp: "MCP 工具文档",
    footerLinkRaixis: "锐识AI",
    footerLinkAbout: "关于智码星图",
    footerLinkSolutions: "AI 深度研究方案",
    footerCopyrightGlobal: "© 2026 Starixs. Source code publicly available under PolyForm NC + MIT (see NOTICE.md).",
    footerCopyrightCn: "© 2026 北京智码星图科技有限公司. All rights reserved.",

    /* Product Tour Page (/product/) */
    prodEyebrow: "字节跳动 Seed · 阿里通义千问",
    prodHeroTitle: "StarDive",
    prodHeroLead: "用中文语音控制 Mac 和 Windows",
    prodHeroDesc: "「搜索框在哪儿？」StarDive 会在你共享的窗口里指给你看。想知道下一步怎么做，可以接着问它。你也可以授权它点击按钮、输入文字。",
    prodBtnMac: "下载 Mac 版",
    prodBtnWin: "下载 Windows 版",
    prodHeroMeta: "macOS 14+（Apple 芯片）· Windows x64",
    prodHeroInstallLink: "安装说明",
    prodSubModes: "工作模式",
    prodSubAlbum: "相册实测",
    prodSubFaq: "开始之前",
    prodSubInstall: "安装",

    prodStep1Eyebrow: "第一步 · 工作模式",
    prodStep1Title: "实现方式，由你决定",
    prodStep1Desc: "同样一句搜索指令，换一种模式，鼠标和键盘的控制权就不同。",
    prodModes: [
      {
        num: "1",
        title: "1. 指示",
        lead: "操纵鼠标标出命令指向",
        desc: "StarDive 指出控件位置，点击决策权留给你。"
      },
      {
        num: "2",
        title: "2. 预演",
        lead: "预演你的命令实现流程",
        desc: "StarDive 为你演示命令输出过程，不向目标提交键鼠操作。"
      },
      {
        num: "3",
        title: "3. 后台",
        lead: "在后台执行指令",
        desc: "StarDive 通过辅助功能或定向事件后台操作共享应用，真实鼠标停留原处。"
      },
      {
        num: "4",
        title: "4. 前台",
        lead: "接管真实键鼠",
        desc: "开启前台授权后，StarDive 使用真实键鼠完成命令。保持目标窗口在最前，随时准备接管操作。"
      }
    ],
    prodModeCta: "看看一句话如何变成一次点击",

    prodStep2Eyebrow: "第二步 · 输入会话，多轮观测",
    prodStep2Title: "打开第二张照片",
    prodStep2Desc: "StarDive 从 5 张照片中筛出 3 张杭州照片。你说「打开第二张照片」，它就会打开《西湖日落》。再让它将这张照片加入收藏，并到收藏夹确认。",
    prodAlbumNote: "使用合成的普通话指令操作 Mac 演示相册，根据控件状态核对每一步的结果。",
    prodAlbumCta: "逐步看画面和用时",
    prodAlbumSlides: [
      "第 1 步 / 共 5 步 — 语音询问相册里有几张照片（识别到 5 张照片）",
      "第 2 步 / 共 5 步 — 筛选杭州照片（筛出 3 张杭州风景照）",
      "第 3 步 / 共 5 步 — 指令「打开第二张照片」，精准打开《西湖日落》",
      "第 4 步 / 共 5 步 — 将《西湖日落》加入我的收藏",
      "第 5 步 / 共 5 步 — 切换到我的收藏，核对已成功收藏"
    ],

    prodStep3Eyebrow: "第三步 · 常见问题",
    prodStep3Title: "开始之前",
    prodStep3Desc: "先在测试窗口试一句，确认共享范围，再决定要不要开麦。",
    prodFaqs: [
      {
        q: "使用 StarDive 需要订阅 ChatGPT 吗？",
        a: "不需要。官方桌面版（macOS v0.0.32、Windows v0.0.34）使用锐识账号，按积分计费。从源码自行编译时，可以使用自己的 API 密钥或本机 Ollama，无需登录锐识账号。"
      },
      {
        q: "Mac 已开启录屏，为什么还弹出授权提示？",
        a: "系统可能保留了旧版的授权记录。在浮窗点「检查录屏权限」，按录屏权限恢复步骤移除旧条目，重新添加「应用程序」里的 StarDive 并重启应用。"
      },
      {
        q: "前台模式和后台模式有什么区别？",
        a: "后台模式通过 macOS 辅助功能或 Windows UIA 操作共享应用，真实鼠标不移动；前台模式仅在你主动开启并选中时才接管键鼠，后台不会静默切前台。"
      },
      {
        q: "可以只共享一个应用吗？",
        a: "可以。在共享设置里选择你要共享的屏幕或应用范围，并在下达任务前核对高亮边界。"
      },
      {
        q: "说到一半改主意，怎么打断它？",
        a: "在连续语音模式下，可以直接插话更正。要立即停止，可点浮窗里的「停止」或连按两次 Esc。"
      },
      {
        q: "代码开源吗？可以商用吗？",
        a: "源码全部公开。历史提交继承自 MIT 许可部分可按原许可使用；智码星图新增原创代码采用 PolyForm Noncommercial 1.0.0，商业使用需另行取得书面授权（详见 NOTICE.md）。"
      },
      {
        q: "怎样让 AI 助手核对旧版 Mac 的安装步骤？",
        a: "把「关于本机」里的芯片型号、macOS 版本和要装的 StarDive 版本告诉助手，核对官方兼容性。当前官方 Mac 安装包要求 Apple 芯片和 macOS 14 或更高版本，Intel Mac 适配计划于 2027 年 1 月启动。"
      }
    ],
    prodInstallCta: "查看安装与权限设置",

    /* Open Source Page (/opensource/) */
    osHeroBadge: "公开仓库 · starixs/StarDive",
    osHeroTitle: "StarDive 开源项目",
    osHeroSub: "一句话，解放双手。StarDive 的桌面客户端、端侧感知、通信协议与安全门禁源码永久全部公开，支持自有密钥、本机模型与 MCP 自由扩展。",
    osBtnRepo: "访问 GitHub 仓库",
    osBtnDownload: "下载桌面版",
    osBtnDiscussions: "GitHub Discussions",
    osStatStars: "GitHub Stars",
    osStatForks: "Forks",
    osStatMac: "macOS 最新版",
    osStatWin: "Windows 最新版",
    osStatLicense: "开源许可",
    osSettingsCap: "StarDive 通用与快捷键设置界面 — 自由切换模型、共享范围、操作模式与双击 Esc 急停。",

    osPledgeTitle: "致开发者的四项承诺",
    osPledges: [
      { title: "1. 长期公开源码", desc: "我们承诺 StarDive 项目源码永久全部公开。" },
      { title: "2. 持续投入维护", desc: "我们将长期投入人力和资源，维护、更新和改进 StarDive。" },
      { title: "3. 认真审阅每个 PR", desc: "我们会及时反馈，并持续合并有价值的改进。" },
      { title: "4. 持续适配国产大模型", desc: "我们会持续改进中文语音识别、屏幕理解和桌面操作的可靠性。" }
    ],
    osFeedbackTitle: "意见反馈与社区共建",
    osFeedbackDesc: "您可以反馈安装问题，提供容易被误识别的语音示例，或提交 PR，帮助接入新模型、适配 Intel Mac。",
    osFeedbackContrib: "阅读贡献指南",
    osFeedbackIssues: "查看 Issues",
    osFeedbackPr: "提交 PR",

    osTourTitle: "从一句话到桌面操作",
    osTourTabs: [
      {
        num: "01",
        label: "语音指令",
        title: "用中文说出您想做的事",
        desc: "按快捷键打开浮窗，说完一条指令即可执行。您可以切换前台和后台模式，连续对话时也能随时补充指令或打断任务。如果有多个操作目标，您可以在浮窗中选择。锁屏后自动停止收音。"
      },
      {
        num: "02",
        label: "共享与权限",
        title: "您可以确认共享范围和系统操作权限",
        desc: "您可以选择共享一块屏幕，其他屏幕始终与任务隔离。任务记录中可以随时查找指令、所用应用和已批准的步骤。如果指令中有表示不确定的词，系统会拦截键鼠操作。点浮窗里的「停止」或连按两次 Esc，可随时接管电脑。"
      },
      {
        num: "03",
        label: "模型选择",
        title: "按需选择 AI 模型",
        desc: "使用锐识账号登录官方版即可开始。源码构建版可使用您自己的云端模型密钥、自定义服务地址、本地 Ollama / vLLM 或 Codex CLI，无需登录锐识账号。"
      }
    ],

    osEdTitle: "开源自编译版 vs 官方发行版",
    osEdDesc: "两个版本共用同一套核心源码。自编译版免登录、可自选模型；官方版登录后即可开箱使用，无需配置密钥。",
    osEdColDim: "对比维度",
    osEdColOss: "开源自编译版（源码构建）",
    osEdColOff: "官方发行版（直接安装）",
    osEdRows: [
      ["登录要求", "无需登录（不含锐识账号入口）", "使用星图锐识账号登录"],
      ["云端模型", "使用自己的 API 密钥，可接入火山方舟、千问、DeepSeek、OpenAI、Gemini、OpenRouter（均支持自定义模型 ID 与 Base URL）", "锐识调用国产大模型理解屏幕内容、规划操作步骤，无需自备多套密钥"],
      ["本地服务", "原生支持 Ollama / LM Studio / llama-server / vLLM、兼容 OpenAI 的 /v1 接口（可选免密钥模式），也可通过 Codex CLI 接入", "由锐识模型规划任务，无需配置本地推理环境"],
      ["计费方式", "云端调用按服务商标准计费，本地模型无调用费", "按锐识账号积分计费"],
      ["语音方案", "自备密钥可逐句或实时识别语音，也可在本地转写（Qwen3-ASR、SenseVoice、Whisper）或输入文字指令", "支持豆包实时音视频与通义实时语音"]
    ],

    osWorkTitle: "工作方式",
    osWorkDesc: "默认后台静默执行不占用鼠标，需要接管键鼠时再显式开启前台模式。",
    osWorkColMode: "模式",
    osWorkColPrompt: "可以这样说",
    osWorkColExec: "执行方式",
    osWorkColMouse: "键鼠占用情况",
    osWorkColStop: "何时停止或接管",
    osWorkRows: [
      ["后台", "「在搜索框输入 苹果并搜索。」", "客户端根据控件类型，通过 AX 或进程事件执行", "不占用键鼠，可照常使用鼠标", "焦点不符、共享范围改变或结果不明确时停止"],
      ["前台", "「只点击一次搜索。」", "需单独开启前台权限并主动选中该模式", "占用键鼠", "移动鼠标或连按两次 Esc 随时接管"]
    ],
    osWorkTip: "首次使用注意事项：请选择一块不含敏感信息的屏幕进行共享。StarDive 只会查看和操作这块屏幕。建议先使用后台模式，随时连按两次 Esc 即可停止任务和语音传输。",
    osWorkPlay: "播放工作方式演示",
    osWorkPause: "暂停工作方式演示",

    osEcoTitle: "模型与语音生态",
    osEcoDesc: "全面开放国产与国际大模型、本地推理引擎、离线语音转写以及外部 MCP 工具接入。",

    osArchTitle: "系统架构",
    osArchDesc: "客户端负责低延迟屏幕感知、全双工语音仲裁和五项最终检查（FinalReviewGate），具体操作由 macOS、Windows 和 Linux 各自的原生模块执行。",

    osGuideTitle: "下载、安装与进阶指南",
    osGuideDesc: "跨平台支持总览与常用开发者命令行参考。",
    osPlatColPlat: "平台",
    osPlatColWay: "下载与安装方式",
    osPlatColNotes: "支持范围与说明",
    osPlatRows: [
      ["macOS 14+ (Apple 芯片)", "下载 Mac 版 DMG · Homebrew · 一键脚本 · 源码构建", "菜单栏、Agent Island、实时语音、单屏严格隔离与后台/前台原生执行；Intel Mac（macOS 14+）适配计划 2027 年 1 月启动"],
      ["Windows 10 / 11 x64", "官方下载页 · GitHub Release (EXE) · 源码构建", "支持语音浮窗、三步引导、10 秒声纹录入和前后台两种操作模式"],
      ["Windows 命令行版", "stardive-windows.exe（MSI）", "仅提供终端入口（不含语音浮窗），支持单屏后台/前台命令行执行"]
    ],
    osAccordions: [
      {
        q: "macOS（Apple Silicon · macOS 14+）一键安装、Homebrew 与源码构建",
        body: "官方发行版可通过 Homebrew 一行安装，或运行一键安装脚本（优先从阿里云 OSS 国内镜像下载并校验 SHA-256）；开发者可直接使用默认免登录模式从源码构建（需 Xcode 命令行工具与 Python 3.11+）。",
        code: "# Homebrew 安装官方发行版\nbrew install --cask starixs/tap/stardive\n\n# 或从源码构建免登录开源版\ngit clone https://github.com/starixs/StarDive.git\ncd StarDive\nSTARDIVE_EDITION=opensource make app"
      },
      {
        q: "Windows（10 / 11 x64）三步上手与使用指南",
        body: "从官方下载页或 GitHub Releases 下载已签名 EXE 安装包，核对发布者为 Beijing Starixs Technology Co., Ltd，安装后按三步引导完成模型、10 秒声纹与单屏共享配置。",
        linkText: "查看 Windows 桌面端指南 ↗",
        linkHref: "https://github.com/starixs/StarDive/blob/main/clients/windows-app/README.md"
      },
      {
        q: "实时语音通道、本机离线转写与单屏严格隔离",
        body: "您可以使用自己的 API 密钥逐句或实时识别语音，也可以用 Qwen3-ASR、SenseVoice 或 Whisper 在本地离线转写单条语音，或直接输入文字指令。StarDive 只会查看和操作您选择共享的单块屏幕。"
      },
      {
        q: "在 Mac 上用一句语音指令试玩 2048",
        body: "查看 GitHub 中文文档中的 2048 实战演示，了解实时屏幕感知与多轮决策配合方式。",
        linkText: "在 GitHub 中文说明中查看 ↗",
        linkHref: "https://github.com/starixs/StarDive/blob/main/README.zh-CN.md"
      },
      {
        q: "连接外部 Coding Agent（MCP 服务 · 11 个工具与调用守则）",
        body: "通过 stdio 提供 11 个标准 MCP 工具，可接入外部编码智能体并严格执行单屏隔离与双击 Esc 急停。",
        code: "stardive mcp",
        linkText: "查看 MCP-CLIENTS.md ↗",
        linkHref: "https://github.com/starixs/StarDive/blob/main/MCP-CLIENTS.md"
      },
      {
        q: "开发者工具：复现浮窗问题与离线验收命令",
        body: "仓库内置完整的离线单测、macOS FreefallClientTests、协议一致性校验及性能基准测试文档。",
        linkText: "查看开发文档与 BENCHMARKS.md ↗",
        linkHref: "https://github.com/starixs/StarDive/blob/main/BENCHMARKS.md"
      }
    ],

    osLicenseTitle: "许可与版本来源",
    osLicenseDesc: "Starixs 在本仓库新增的 StarDive 原创代码与改动采用 PolyForm Noncommercial 1.0.0 非商业许可；独立发布前的既有历史提交继续按原 MIT 许可公开，商业使用与详细范围见 NOTICE.md。",
    osLicenseBtn: "查看 NOTICE.md ↗",
    osCommTitle: "社区交流与贡献",
    osCommDesc: "欢迎在 GitHub Discussions 留言讨论、提交 PR，或扫码加入 StarDive 交流群与维护者直接沟通。",

    /* Download Page */
    dlHeroTitle: "下载 StarDive",
    dlHeroDesc: "用语音或文字让 StarDive 帮您完成任务。项目源代码全部公开，现已支持 Windows、macOS 系统。",
    dlShareBtn: "分享下载页",
    dlIntroBtn: "查看产品介绍",
    dlGithubBtn: "GitHub 开源仓库",
    dlSectionHeading: "多端适配，下载即享体验。",
    dlInstallTitle: "安装说明",
    dlRecommended: "当前设备推荐",
    dlMacReq: "macOS 14 及以上 · Apple 芯片",
    dlMacBadge: "Apple 已签名公证 · 支持应用内更新",
    dlMacBtnGlobal: "下载 macOS 安装包 (.dmg)",
    dlMacBtnCn: "下载 macOS 安装包 (.dmg)",
    dlMacAltGlobal: "国内高速直链",
    dlMacAltCn: "GitHub 备用下载",
    dlMacSteps: [
      "1. 双击打开 .dmg 镜像，将 StarDive.app 拖入「应用程序」文件夹。",
      "2. 从「应用程序」启动 StarDive，登录锐识账号。确认单屏共享范围后，按需开启屏幕录制、辅助功能和麦克风。",
      "3. 已安装 StarDive？在菜单栏中选择「检查更新…」即可升级。"
    ],
    dlWinReq: "Windows 10 / 11 x64",
    dlWinBadge: "中文图形助手 · 已签名 · 可选每日检查更新",
    dlWinBtnGlobal: "下载 Windows 安装包 (.exe)",
    dlWinBtnCn: "下载 Windows 安装包 (.exe)",
    dlWinAltGlobal: "国内高速直链",
    dlWinAltCn: "GitHub 备用下载",
    dlWinCliLink: "CLI / MSI",
    dlWinSteps: [
      "1. 双击 EXE，确认发布者为 Beijing Starixs Technology Co., Ltd，选择安装目录。",
      "2. 安装完成后打开 StarDive 智能助手，按提示配置模型与单屏共享范围。",
      "3. 在「通用与快捷键 → 通用 → 启动与更新」中手动检查，或开启每日检查。下载前会请你确认。"
    ],
    ossDrawerToggle: "展开 Homebrew / 源码编译 / MCP 命令 ↓",
    ossDrawerHide: "收起编译与 MCP 命令 ↑",
    dlReleasedPrefix: "发布日期",
    dlCopySha: "复制 SHA-256",
    dlCopied: "已复制",
    dlShareCopied: "下载页链接已复制到剪贴板",

    ossTitle: "开源自编译版（彻底不含锐识登录入口）",
    ossDesc: "默认以 STARDIVE_EDITION=opensource 从源码构建，界面与流程中无锐识账号登录入口。自由配置自有 API Key、本机 Ollama / vLLM、离线语音模型与 11 个 MCP 工具。",
    ossBrewTitle: "macOS Homebrew 一行安装",
    ossCurlTitle: "macOS 官方脚本快速安装",
    ossSourceTitle: "从源码构建免登录开源版",
    ossMcpTitle: "直连外部编码智能体（MCP）",
    copyCmd: "复制命令",

    trustManifestTitle: "各平台校验文件与签名更新清单",
    trustManifestDesc: "下载完成后请核对安装包对应的 SHA-256 校验值；以下为各平台最新校验文件、更新清单及 Ed25519 签名。",
    trustDevTitle: "开发者与源码构建",
    trustDevDesc: "从源码编译的开源版纯走自有 API Key、自定义兼容源或本机 Ollama，不含锐识账号登录入口，无需注册或登录锐识。",
    trustDevBtn: "前往 starixs/StarDive",
    trustCommTitleEn: "Community & Feedback",
    trustCommDescEn: "Join GitHub Discussions or open an issue for bugs and model adapters.",
    trustCommTitleZh: "StarDive 交流与反馈群",
    trustCommDescZh: "微信或 QQ 扫码进群，反馈安装、模型适配与使用建议。",
    trustQrWechat: "微信反馈群",
    trustQrQq: "QQ 交流群",
    trustToggleQr: "展开微信 / QQ 交流群二维码"
  }
};
