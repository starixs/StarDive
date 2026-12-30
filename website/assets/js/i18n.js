/* StarDive bilingual dictionary & dual-domain configuration
 * - stardive.cc (or ?domain=cc / ?region=cn): China region default (zh, Aliyun OSS primary, ICP footer, WeChat/QQ QR)
 * - stardive.ai (or default): Global region default (en, GitHub Releases primary, global footer, GitHub Discussions)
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
      version: "0.0.30",
      tag: "v0.0.30",
      published: "2026-12-28",
      name: "StarDive-macOS.dmg",
      sizeBytes: 249988729,
      sha256: "052aa7bc1bfcf6d60dc8db38bb26a58002760306d0d6a79860344b2afce68ef1",
      teamId: "2AR7MGAGB6",
      ossUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/StarDive-macOS.dmg",
      githubUrl: "https://github.com/starixs/StarDive/releases/download/v0.0.30/StarDive-macOS.dmg",
      manifestUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/stardive-update.json",
      sigUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/stardive-update.json.sig",
      sumsUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/SHA256SUMS"
    },
    win: {
      version: "0.0.29",
      tag: "vwindows-0.0.29",
      published: "2026-12-28",
      name: "StarDive-windows-x64.exe",
      sizeBytes: 224340480,
      sha256: "55dd64c26494b750e43c47512d4508d7ac2a1a6f1904c2866025e835e0afa63e",
      publisher: "Beijing Starixs Technology Co., Ltd",
      ossUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/windows/StarDive-windows-x64.exe",
      githubUrl: "https://github.com/starixs/StarDive/releases/download/vwindows-0.0.29/StarDive-windows-x64.exe",
      manifestUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/windows/stardive-update.json",
      sigUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/windows/stardive-update.json.sig",
      sumsUrl: "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/windows/SHA256SUMS"
    }
  },
  chapters: [2.0, 7.2, 11.6, 16.6, 22.0, 28.6]
};

window.STARDIVE_I18N = {
  en: {
    metaHomeTitle: "StarDive — Open-Source Voice & Screen Desktop AI Agent for macOS & Windows",
    metaHomeDesc: "Open-source alternative to OpenAI Skydive for macOS and Windows. Native background AX/UIA execution without hijacking your mouse, Agent Island, local FastBrain, Ollama & MCP.",
    metaDlTitle: "Download StarDive — macOS & Windows Desktop Installers & Open-Source Build",
    metaDlDesc: "Download signed StarDive installers for macOS Apple Silicon and Windows 10/11 x64, verify SHA-256 checksums, or build the login-free open-source edition.",

    navDemos: "Demos",
    navCapabilities: "Capabilities",
    navCompare: "Compare",
    navFaq: "FAQ",
    navDownload: "Download",
    navHome: "Overview",
    langSwitch: "中文",
    ghStarLabel: "Star",

    heroPill: "macOS v0.0.30 · Windows v0.0.29 · Open Source",
    heroTitle: "Control your desktop with one sentence.",
    heroSub: "Open-source alternative to OpenAI Skydive for macOS & Windows. Native background AX/UIA execution without hijacking your cursor, floating Agent Island, and zero model lock-in.",
    heroPrimaryDefault: "Download StarDive",
    heroPrimaryMac: "Download for macOS",
    heroPrimaryWin: "Download for Windows",
    heroSecondary: "Watch 6-Step Flow",
    heroPlayBtn: "Play Keynote Demo (20s)",
    heroCaptionLead: "Voice-Controlled Keynote:",
    heroCaptionText: "“Move the aurora slide to the front” → “Change title to Chasing the Light, then play”",

    wfTitle: "From one instruction to a finished task",
    wfDesc: "Click any step to jump straight to that moment in the 38-second Notes checklist demo. You control the shared screen, execution mode, and can stop anytime.",
    wfPlayBtn: "Play 6-Step Demo (38s)",
    wfStepPrefix: "Step",
    steps: [
      { title: "Launch StarDive", desc: "Start from the menu bar or shortcut with optional voiceprint lock." },
      { title: "Pick One Shared Screen", desc: "Strict single-screen isolation keeps every other monitor private." },
      { title: "Speak or Type", desc: "Issue commands in English or Mandarin; microphone is always optional." },
      { title: "Choose Background or Drive", desc: "Run silently via native AX/UIA without taking your mouse, or authorize foreground Drive." },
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
    cap4Text: "Source builds include zero proprietary account gates. Bring your own API keys, run local Ollama / LM Studio / vLLM, use on-device Qwen3-ASR / SenseVoice / Whisper, or wire Claude Code and Cursor directly via stardive mcp.",

    cmpTitle: "StarDive vs. OpenAI Skydive & Freefall",
    cmpDesc: "Built on the public history of Freefall and independently engineered for low-latency native execution across macOS and Windows.",
    cmpColFeature: "Capability",
    cmpColSd: "StarDive",
    cmpColSky: "OpenAI Skydive",
    cmpColFf: "Upstream Freefall",
    cmpRows: [
      ["Background control (no cursor hijack)", "Native macOS AX & Windows UIA — keep working while tasks run", "Foreground mouse & keyboard takeover", "macOS AX (Windows preview)"],
      ["Agent Island & A2UI widgets", "Floating Agent Island + 60fps native timers, checklists & cards", "Basic overlay prompt", "Menu bar popover"],
      ["Local FastBrain perception", "Swift Metal 32×32 (Mac) + D3D11 30fps (Win) + 1ms DSL", "Cloud-driven pipeline", "ScreenCaptureKit"],
      ["Cross-platform native apps", "macOS 14+ (Swift 6) + Windows 10/11 (Rust + Tauri 2) + Linux CLI", "macOS only (closed beta)", "macOS (Win/Linux preview)"],
      ["Models & on-device voice", "EN & ZH · BYOK, Ollama / vLLM, Codex CLI, local Qwen3-ASR / Whisper", "OpenAI models only", "Global APIs + Ollama"],
      ["MCP & safety boundaries", "11 stdio MCP tools + strict single-screen isolation + double-Esc", "None", "MCP tools"]
    ],

    archTitle: "One open pipeline from screen perception to action",
    archDesc: "Every boundary — capture, planning, safety gate, and platform execution — is auditable in the repository.",
    archDoc1: "Architecture & Docs",
    archDoc2: "MCP Integration Guide",
    archDoc3: "Security & Privacy",
    archDoc4: "Contributing Guide",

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
    ctaSecondary: "Join GitHub Discussions",

    footerTagline: "Open-source voice & screen desktop AI agent for macOS and Windows. Built by Starixs.",
    footerColProduct: "Product",
    footerColOpenSource: "Open Source",
    footerColResources: "Resources",
    footerLinkReleases: "GitHub Releases",
    footerLinkDiscussions: "GitHub Discussions",
    footerLinkIssues: "Report an Issue",
    footerLinkLicense: "License (NOTICE.md)",
    footerLinkSecurity: "Security Policy",
    footerLinkMcp: "MCP Clients",
    footerCopyrightGlobal: "© 2026 Starixs. Source code publicly available under PolyForm NC + MIT (see NOTICE.md).",
    footerCopyrightCn: "© 2026 北京智码星图科技有限公司 (Starixs). All rights reserved.",

    /* Download Page */
    dlHeroTitle: "Download StarDive",
    dlHeroDesc: "Control your desktop with voice or text. Source code is fully public, with native support for macOS and Windows.",
    dlShareBtn: "Share Download Page",
    dlIntroBtn: "View Product Intro",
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
    ossDesc: "Compile from source with STARDIVE_EDITION=opensource (default). No Raixis login screen — configure your own API keys (Volcengine Ark, Qwen, DeepSeek, OpenAI, Anthropic, Gemini, OpenRouter), local Ollama / vLLM, on-device ASR, and 11 stdio MCP tools.",
    ossBrewTitle: "macOS Homebrew Cask",
    ossCurlTitle: "macOS Quick Install Script",
    ossSourceTitle: "Build Login-Free Edition from Source",
    ossMcpTitle: "Connect Claude Code / Cursor via MCP",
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
    metaHomeDesc: "对标 OpenAI Skydive 的 macOS 与 Windows 原生语音桌面助手。原生后台 AX/UIA 不抢鼠标，随行灵动岛 A2UI，本地快脑感知，全模型与 Ollama/MCP 自由接入。",
    metaDlTitle: "下载 StarDive — macOS & Windows 桌面安装包与开源构建",
    metaDlDesc: "下载已签名的 macOS Apple 芯片与 Windows 10/11 x64 安装包，核对 SHA-256 校验值，或直接从源码构建免登录开源版。",

    navDemos: "实拍演示",
    navCapabilities: "核心能力",
    navCompare: "竞品对比",
    navFaq: "常见问题",
    navDownload: "立即下载",
    navHome: "返回官网",
    langSwitch: "EN",
    ghStarLabel: "Star",

    heroPill: "Mac v0.0.30 · Win v0.0.29 · 源码全部公开",
    heroTitle: "一句话，让电脑自己把活干完。",
    heroSub: "对标 OpenAI Skydive 的 macOS 与 Windows 原生语音桌面助手。后台静默执行不抢鼠标，随行灵动岛实时反馈，云端与本地模型全开放。",
    heroPrimaryDefault: "下载 StarDive",
    heroPrimaryMac: "下载 macOS 版",
    heroPrimaryWin: "下载 Windows 版",
    heroSecondary: "看六步完整流程",
    heroPlayBtn: "播放 Keynote 声控演示（20 秒）",
    heroCaptionLead: "语音操控 Keynote：",
    heroCaptionText: "“把极光那一页移到最前面” → “标题改成「追光之旅」，然后播放”",

    wfTitle: "从一句话到完成任务",
    wfDesc: "点击右侧任意步骤，即可精准跳转 38 秒备忘录整理演示的对应节点。共享屏幕范围、执行模式与急停权力始终在你手里。",
    wfPlayBtn: "播放六步流程演示（38 秒）",
    wfStepPrefix: "第",
    steps: [
      { title: "唤起 StarDive", desc: "菜单栏或快捷键一键启动，可选 10 秒声纹锁防误触。" },
      { title: "选定单一共享屏幕", desc: "单屏严格隔离，其余显示器画面全程不可见。" },
      { title: "语音或文字下指令", desc: "支持中英文连续对话，也可纯文字输入，不开麦也能用。" },
      { title: "选择后台静默或前台接管", desc: "后台走原生 AX/UIA 不抢鼠标，前台模式需显式切换授权。" },
      { title: "随行灵动岛看进度", desc: "执行状态与原生 A2UI 小组件实时呈现，无需来回切窗。" },
      { title: "随时补充或双击 Esc 急停", desc: "连续语音可直接打断，任意界面连按两次 Esc 立即停手。" }
    ],

    capTitle: "全链路原生工程，不是网页套壳",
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
    cap4Text: "开源源码构建彻底不含锐识登录入口。自由接入自有 API Key、本机 Ollama / LM Studio / vLLM、离线 Qwen3-ASR / SenseVoice / Whisper，或通过 stardive mcp 直连 Claude Code 与 Cursor。",

    cmpTitle: "为什么选择 StarDive？",
    cmpDesc: "基于 Freefall 公开历史独立演进，专注端侧低延迟、不抢鼠标的后台控制与全模型零锁定。",
    cmpColFeature: "核心能力",
    cmpColSd: "StarDive",
    cmpColSky: "OpenAI Skydive",
    cmpColFf: "上游 Freefall",
    cmpRows: [
      ["后台静默操作（不抢鼠标）", "原生 macOS AX & Windows UIA，手继续干活、后台自动完成", "前台接管键鼠", "macOS AX（Windows 预览）"],
      ["随行灵动岛 & A2UI 微界面", "Agent Island 浮窗 + 60fps 原生倒计时、清单与信息卡", "基础浮层提示", "菜单栏弹框"],
      ["端侧低延迟快脑感知", "Swift Metal 32×32（Mac）+ D3D11 30fps（Win）+ 1ms DSL", "云端主导", "ScreenCaptureKit"],
      ["跨平台原生客户端", "macOS 14+（Swift 6）+ Windows 10/11（Rust + Tauri 2）+ Linux CLI", "仅 macOS（闭源测试）", "macOS（Win/Linux 预览）"],
      ["多模型与离线语音", "中英双语 · 自有 Key、Ollama/vLLM、Codex CLI、本机 Qwen3-ASR/Whisper", "仅 OpenAI 模型", "国际 API + Ollama"],
      ["MCP 与安全边界", "11 个 stdio MCP 工具 + 单屏严格隔离 + 双击 Esc 急停", "无", "MCP 工具"]
    ],

    archTitle: "从屏幕感知到指令执行，架构全公开",
    archDesc: "采集、快脑、规划大脑、安全门禁与跨端执行层全部开源，欢迎审阅与共建。",
    archDoc1: "架构与开发文档",
    archDoc2: "MCP 客户端接入",
    archDoc3: "安全与隐私边界",
    archDoc4: "贡献指南",

    faqTitle: "常见问题",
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
        q: "操作途中想叫停怎么办？",
        a: "在任何应用界面连续按两次 Esc 即可立刻中止全部动作；也可以点击随行灵动岛上的「停止」按钮，或在连续语音模式下直接开口打断。"
      },
      {
        q: "后台模式和前台模式有什么区别？",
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
    ctaSecondary: "进入 GitHub Discussions",

    footerTagline: "开源原生语音桌面 AI 助手（macOS & Windows），由北京智码星图（Starixs）长期维护。",
    footerColProduct: "产品",
    footerColOpenSource: "开源社区",
    footerColResources: "文档与规范",
    footerLinkReleases: "GitHub Releases",
    footerLinkDiscussions: "GitHub Discussions",
    footerLinkIssues: "提交 Issue",
    footerLinkLicense: "开源协议（NOTICE.md）",
    footerLinkSecurity: "安全与隐私说明",
    footerLinkMcp: "MCP 工具文档",
    footerCopyrightGlobal: "© 2026 Starixs. Source code publicly available under PolyForm NC + MIT (see NOTICE.md).",
    footerCopyrightCn: "© 2026 北京智码星图科技有限公司. All rights reserved.",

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
    ossDesc: "默认以 STARDIVE_EDITION=opensource 从源码构建，界面与流程中无锐识账号登录入口。自由配置自有 API Key（火山方舟 / 通义千问 / DeepSeek / OpenAI / Anthropic / Gemini / OpenRouter）、本机 Ollama / vLLM、离线语音模型与 11 个 MCP 工具。",
    ossBrewTitle: "macOS Homebrew 一行安装",
    ossCurlTitle: "macOS 官方脚本快速安装",
    ossSourceTitle: "从源码构建免登录开源版",
    ossMcpTitle: "直连 Claude Code / Cursor（MCP）",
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
