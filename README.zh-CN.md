<p align="center">
  <img src="assets/social-preview.png" width="100%" alt="StarDive · 面向 macOS 与 Windows 的开源原生语音桌面 AI Agent" />
</p>

<p align="center"><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/globe.svg" width="14" height="14" valign="middle" alt="" /> <a href="README.md">English</a> · <b>简体中文</b></p>

<h1 align="center">StarDive — 开源跨平台原生语音桌面 AI Agent</h1>

<p align="center"><b>一句话，解放双手</b><br />面向 <b>macOS · Windows</b> 的开源原生语音桌面 AI Agent（基于 <b>Freefall</b> 公开历史演进，支持中英文）。<br />默认 <b>前台（Drive）</b> 模式真实键鼠执行，移动鼠标随时接管、双击 <code>Esc</code> 立即叫停，并可选 <b>后台（Background）</b> 模式不抢鼠标。</p>

<p align="center"><b><a href="https://stardive.cc">StarDive 官网</a></b> · <b><a href="https://stardive.cc/download/">官方下载页</a></b> · <a href="#demos">实拍演示</a> · <a href="#why-stardive">核心优势</a> · <a href="#editions">版本对比</a> · <a href="#modes">工作方式</a> · <a href="#install">下载指南</a> · <a href="#community">社区交流</a></p>

<p align="center"><a href="https://github.com/starixs/StarDive/stargazers"><img src="https://img.shields.io/github/stars/starixs/StarDive?style=flat-square&logo=github&logoColor=white&label=Stars&color=1D4ED8&labelColor=18181B" alt="GitHub Stars" /></a> <a href="https://github.com/starixs/StarDive/network/members"><img src="https://img.shields.io/github/forks/starixs/StarDive?style=flat-square&logo=git&logoColor=white&label=Forks&color=334155&labelColor=18181B" alt="GitHub Forks" /></a> <a href="https://github.com/starixs/StarDive/graphs/contributors"><img src="https://img.shields.io/github/contributors/starixs/StarDive?style=flat-square&logo=github&logoColor=white&label=Contributors&color=0F766E&labelColor=18181B" alt="Contributors" /></a> <a href="https://github.com/starixs/StarDive/commits/main"><img src="https://img.shields.io/github/commit-activity/w/starixs/StarDive?style=flat-square&logo=github&logoColor=white&label=Commits&color=0F766E&labelColor=18181B" alt="Commit Activity" /></a> <a href="https://github.com/starixs/StarDive/commits/main"><img src="https://img.shields.io/github/last-commit/starixs/StarDive?style=flat-square&logo=git&logoColor=white&label=Last%20Commit&color=334155&labelColor=18181B" alt="Last Commit" /></a></p>

<p align="center"><a href="https://github.com/starixs/StarDive/releases"><img src="https://img.shields.io/badge/Release-v0.0.35-1D4ED8?style=flat-square&logo=github&logoColor=white&labelColor=18181B" alt="Release v0.0.35" /></a> <img src="https://img.shields.io/badge/macOS-14%2B%20Apple%20Silicon-1D4ED8?style=flat-square&logo=apple&logoColor=white&labelColor=18181B" alt="macOS 14+ Apple Silicon" /> <img src="https://img.shields.io/badge/Windows-10%20%2F%2011%20x64-1D4ED8?style=flat-square&logo=windows11&logoColor=white&labelColor=18181B" alt="Windows 10/11 x64" /> <a href="NOTICE.md"><img src="https://img.shields.io/badge/License-PolyForm%20NC%20%2B%20MIT-0F766E?style=flat-square&logo=opensourceinitiative&logoColor=white&labelColor=18181B" alt="License" /></a></p>

<p align="center"><a href="https://stardive.cc/download/"><img src="https://img.shields.io/badge/%E4%B8%8B%E8%BD%BD%E6%A1%8C%E9%9D%A2%E7%89%88-macOS%20%C2%B7%20Windows-1D4ED8?style=for-the-badge&logo=apple&logoColor=white&labelColor=111827" height="34" alt="下载桌面版" /></a> <a href="DOUBAO.zh-CN.md"><img src="https://img.shields.io/badge/%E9%A6%96%E6%AC%A1%E8%AE%BE%E7%BD%AE-Quick%20Start-18181B?style=for-the-badge&logo=readthedocs&logoColor=white&labelColor=334155" height="34" alt="首次设置" /></a> <a href="https://github.com/starixs/StarDive/discussions"><img src="https://img.shields.io/badge/GitHub-Discussions-0F766E?style=for-the-badge&logo=github&logoColor=white&labelColor=18181B" height="34" alt="GitHub Discussions" /></a> <a href="#community"><img src="https://img.shields.io/badge/QQ-%E4%BA%A4%E6%B5%81%E7%BE%A4-12B7F5?style=for-the-badge&logo=tencentqq&logoColor=white&labelColor=18181B" height="34" alt="QQ 交流群" /></a> <a href="https://github.com/starixs/StarDive/stargazers"><img src="https://img.shields.io/github/stars/starixs/StarDive?style=for-the-badge&logo=github&logoColor=white&label=GitHub%20Stars&color=1D4ED8&labelColor=18181B" height="34" alt="Star on GitHub" /></a></p>

<p align="center"><sub>Mac v0.0.30 · macOS 14+（Apple 芯片） · Windows 10 / 11 x64（v0.0.29） · 独立发行版<br />macOS Apple Silicon DMG · Windows EXE / MSI · Intel Mac 2027.01 适配中</sub></p>

<a id="demos"></a>

<p align="center">
  <a href="assets/readme/demo-keynote.mp4">
    <img src="assets/readme/demo-keynote.webp" width="820" alt="StarDive 语音操控 macOS Keynote 演示：调整页序、修改标题并开始播放" />
  </a><br />
  <sub><b>语音操控 Keynote 演示（20 秒）：</b>「把极光那一页移到最前面」→「标题改成『追光之旅』，然后播放」 · <a href="assets/readme/demo-keynote.mp4">720p 原画 MP4</a></sub>
</p>

<p align="center">
  <a href="assets/readme/demo-notes.mp4">
    <img src="assets/readme/demo-notes.webp" width="820" alt="StarDive 六步完整流程演示：用语音将备忘录转为核对清单" />
  </a><br />
  <sub><b>六步端到端流程演示（38 秒）：</b>选择共享范围 → 语音下达指令 → 选中转为核对清单 → 随时补充与叫停 · <a href="assets/readme/demo-notes.mp4">720p 原画 MP4</a></sub>
</p>

<details>
<summary>查看 StarDive 通用与快捷键设置界面</summary>
<p align="center">
  <img src="assets/readme-introduction/general-settings.png" width="760" alt="StarDive 通用与快捷键设置" /><br />
  <sub>StarDive 随行小岛与操作设置</sub>
</p>
</details>

<br />

<a id="contribute"></a>

## 致开发者的四项承诺

1. **长期公开源码**  
   我们承诺 StarDive 项目源码永久全部公开。
2. **持续投入维护**  
   我们将长期投入人力和资源，维护、更新和改进 StarDive。
3. **认真审阅每个 PR**  
   我们会及时反馈，并持续合并有价值的改进。
4. **持续适配国产大模型**  
   我们会改进中文语音识别、屏幕理解和桌面操作的可靠性。

### 意见反馈

安装卡住的步骤、容易听错的测试短句、新的模型接入，或 Intel Mac 适配，都可以是你的第一个 PR。

[阅读贡献指南](CONTRIBUTING.md) · [GitHub Discussions](https://github.com/starixs/StarDive/discussions) · [查看 Issues](https://github.com/starixs/StarDive/issues) · [提交 PR](https://github.com/starixs/StarDive/compare)

---

<a id="why-stardive"></a>

## 为什么选 StarDive？

基于 Freefall 公开历史并独立演进，作为面向 macOS 与 Windows 的开源原生语音桌面 AI Agent，StarDive 聚焦 **端侧低延迟、前台可控与后台不抢鼠标双模式，以及全模型零锁定**：

| 核心能力 | StarDive | 闭源语音桌面 Agent | 上游 Freefall |
|---|---|---|---|
| **前台可控 &amp; 后台静默双模式** | **前台（默认）** 移动鼠标随时接管 + **原生 macOS AX &amp; Windows UIA 后台**不抢鼠标 | 仅前台接管键鼠 | macOS AX（Windows 预览） |
| **随行灵动岛 &amp; A2UI 微界面** | **Agent Island** + 原生 **A2UI 小组件**（60fps 倒计时、待办、信息卡） | 浮层提示 | 菜单栏弹框 |
| **端侧低延迟快脑感知** | **Swift Metal 32×32**（Mac）+ **D3D11 30fps**（Win）+ 1ms 流式 DSL | 云端主导 | ScreenCaptureKit |
| **跨平台原生桌面客户端** | **macOS 14+（Swift 6）** + **Windows 10/11（Rust + Tauri 2）** + Linux CLI | 仅 macOS（闭源测试） | macOS（Win/Linux 预览） |
| **多模型、本机语音与中英双语** | **中英双语**；自有 Key、**Ollama / vLLM**、Codex CLI、本机 **Qwen3-ASR / SenseVoice / Whisper** | 单一闭源云端模型 | 国际 API + Ollama |
| **外部 Coding Agent 接入（MCP）** | **11 个 stdio MCP 工具**，直连 Claude Code / Cursor / Codex + 单屏严格隔离 | 无 | MCP 工具 |

> 正在找 **Freefall Windows 版**，或可接本地模型的开源原生语音桌面 Agent？StarDive 同时提供原生 macOS（Swift 6）与 Windows（Rust + Tauri 2）桌面端，免绑定云端模型。

---

## 从一句话到桌面操作

<a id="随行小岛自然中文打断后台前台双模式"></a>

<h3 align="center">用中文说出您想做的事</h3>

<p align="center">您可以按快捷键打开浮窗，单次指令在说完即执行。<br />可切换后台静默或前台可控模式，连续语音下也能随时补充或打断。<br />遇到多个操作目标时，可在浮窗点选。锁屏后自动停止收音。</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/stage-voice-dark.webp" />
    <source media="(prefers-color-scheme: light)" srcset="assets/readme-introduction/agent-island.png" />
    <img src="assets/readme-introduction/agent-island.png" width="100%" alt="Agent Island 随行小岛与后台前台双模式" />
  </picture>
</p>

<br />

<a id="每一步全量留痕安全边界锁死执行端"></a>

<h3 align="center">您可以确认共享范围和系统操作权限</h3>

<p align="center">您可以自由选择要共享的单一屏幕，其余屏幕全程严格隔离。<br />任务记录中可以随时查找指令、所用应用和已批准的步骤。<br />当您说出不确定词语时，系统会自动拦截键鼠操作。<br />点浮窗里的「停止」或连按两次 <code>Esc</code>，可随时接管电脑。</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/stage-history-dark.webp" />
    <img src="assets/readme-introduction/task-history.png" width="100%" alt="StarDive 任务记录深浅色界面" />
  </picture>
</p>

<br />

<a id="快脑本地低延迟感知--全模型自由接入"></a>

<h3 align="center">支持模型的自由选择</h3>

<p align="center">官方发行版通过锐识账号开箱即用。<br />源码构建版可使用您自己的云端模型密钥、自定义服务地址、本地 Ollama / vLLM 或 Codex CLI，无需登录锐识账号。</p>

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/stage-fastbrain-dark.webp" />
    <img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/stage-fastbrain-light.webp" width="100%" alt="快脑本地感知与多模型设置" />
  </picture>
</p>

---

<a id="editions"></a>

## 开源自编译版 vs 官方发行版

两个版本使用同一套公开核心源码，你可以根据「**自由配模型 / 免登录**」还是「**下载即用 / 免折腾密钥**」按需选择：

| 对比维度 | 开源自编译版（源码构建） | 官方发行版（安装包直装） |
|---|---|---|
| **登录要求** | **无需登录**（不含锐识账号入口） | 使用**星图锐识账号**登录 |
| **云端模型** | 纯走「自有密钥 / 本地模型 / 自定义」：火山方舟、千问、DeepSeek、OpenAI、Anthropic、Gemini、OpenRouter（均支持自定义模型 ID 与 Base URL） | 内置通过锐识调用国产大模型理解画面与规划操作，无需自备多套 Key |
| **本地服务** | 原生支持 **Ollama / LM Studio / llama-server / vLLM**、任意 OpenAI 兼容 `/v1` 接口（免 Key 可选）及 **ChatGPT 订阅（经 Codex CLI）** | 固定走锐识规划模型，免配置本地推理环境 |
| **计费方式** | 按你自选的云端服务商计费，本地模型零费用 | 按锐识账号积分计费 |
| **语音方案** | 支持自备密钥按句/实时识别、本机单次转写（**Qwen3-ASR / SenseVoice / 本机 Whisper**）或文字指令 | 支持**豆包实时音视频**与**千问实时语音**（开箱即用，无需本机转写配置） |
| **获取方式** | `git clone` 后本地执行 `make app`（Mac，稳定签名免反复授权）或 [Windows 源码构建](clients/windows-app/README.md) | [macOS DMG](https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/StarDive-macOS.dmg) / Homebrew / 一键脚本，或 [Windows EXE](https://github.com/starixs/StarDive/releases/tag/vwindows-0.0.33) |
| **推荐人群** | 开发者、已有 API Key / 本地模型用户、需要二次开发或私有接口的极客 | 希望 1 分钟开箱体验中文实时语音桌面控制的普通用户 |

---

<a id="modes"></a>

## 工作方式

StarDive 提供两种执行模式，默认 **前台（Drive）** 模式直接操作且移动鼠标可随时接管，并可选 **后台（Background）** 模式（通过原生 AX / UIA 在后台执行，不移动鼠标）：

| 模式 | 可以这样说 | 谁来操作 | 真实键鼠投递 | 安全与接管边界 |
|---|---|---|---|---|
| **前台（默认）** | 「只点击一次搜索。」 | 客户端直接投递前台真实键鼠操作 | **真实键鼠** | 移动鼠标随时接管，或**连按两次 `Esc`** 立即停止 |
| **后台** | 「在搜索框输入苹果并搜索。」 | 客户端按控件能力通过原生 AX / UIA / 进程事件执行，不移动光标 | **后台静默** | 鼠标留给你；焦点不符、共享变更或效果不明时停止 |

> [!TIP]
> **首次安全试用建议**：选择一块不含敏感信息的屏幕共享（多屏环境下仅看并操作所选屏幕，其余屏幕完全隔离）→ 默认使用 **前台** 模式（移动鼠标即可随时接管），希望不抢鼠标时可切换 **后台** 模式 → 任何时候**连按两次 `Esc`** 立即停止任务与语音传输（Windows 管理员窗口拦截快捷键时，请点浮窗「停止」）。详见 [安全与数据去向](SECURITY.md)。

---

## 模型与语音生态

<p>
  <kbd><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-doubao.svg" width="15" height="15" valign="middle" alt="" /> 豆包 Seed 2.2 Turbo</kbd> &nbsp;
  <kbd><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-qwen.svg" width="15" height="15" valign="middle" alt="" /> 通义千问 / 实时语音</kbd> &nbsp;
  <kbd><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-deepseek.svg" width="15" height="15" valign="middle" alt="" /> DeepSeek</kbd> &nbsp;
  <kbd><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-ollama.svg" width="15" height="15" valign="middle" alt="" /> Ollama 本地模型</kbd> &nbsp;
  <kbd><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-local.svg" width="15" height="15" valign="middle" alt="" /> LM Studio / vLLM</kbd> &nbsp;
  <kbd><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-openai.svg" width="15" height="15" valign="middle" alt="" /> OpenAI / Codex CLI</kbd> &nbsp;
  <kbd><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-claude.svg" width="15" height="15" valign="middle" alt="" /> Anthropic Claude</kbd> &nbsp;
  <kbd><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-gemini.svg" width="15" height="15" valign="middle" alt="" /> Google Gemini</kbd> &nbsp;
  <kbd><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-openrouter.svg" width="15" height="15" valign="middle" alt="" /> OpenRouter</kbd> &nbsp;
  <kbd><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-voice.svg" width="15" height="15" valign="middle" alt="" /> Qwen3-ASR / SenseVoice / Whisper</kbd> &nbsp;
  <kbd><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-mcp.svg" width="15" height="15" valign="middle" alt="" /> MCP 外部接入</kbd>
</p>

---

<a id="architecture"></a>

## 系统架构

围绕实时流式桌面交互范式并基于 **Freefall** 公开核心持续演进，StarDive 将端侧低延迟感知、全双工语音仲裁与客户端五道 FinalReviewGate 终审解耦到 macOS、Windows 与 Linux 原生执行层：

<p align="center">
  <img src="assets/readme/architecture-zh.png" width="100%" alt="StarDive 系统架构图" />
</p>

---

<a id="quick-start"></a>
<a id="install"></a>

## 下载、安装与进阶指南

### 跨平台支持总览

| 平台 | 入口与交付物 | 支持范围与说明 |
|---|---|---|
| **macOS 14+ (Apple 芯片)** | [下载 Mac 版 DMG](https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/StarDive-macOS.dmg) · Homebrew · 一键脚本 · `StarDive.app` | 菜单栏、Agent Island、实时语音、单屏严格隔离与后台/前台原生执行；**Intel Mac（macOS 14+）适配计划 2027 年 1 月启动** |
| **Windows 10 / 11 x64** | [GitHub Release (EXE)](https://github.com/starixs/StarDive/releases/tag/vwindows-0.0.33) · [官方下载页](https://stardive.cc/download/) · [源码构建](clients/windows-app/README.md) | 语音浮窗、3 步引导与 10 秒声纹、后台与前台双模式操作（核对主分支新版，旧版 0.0.6 不支持锐识账号） |
| **Windows 命令行版** | [`stardive-windows.exe`（MSI）](clients/windows/README.md) | 仅提供终端入口（不含语音浮窗），支持单屏后台/前台命令行执行 |

<details open>
<summary><picture><source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/apple-dark.svg" /><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/apple.svg" width="18" height="18" valign="middle" alt="" /></picture> &nbsp;<strong>macOS（Apple Silicon · macOS 14+）一键安装、Homebrew 与源码构建</strong></summary>

<blockquote>

- **Homebrew 安装**（官方发行版）：

```sh
brew install --cask starixs/tap/stardive
```

- **一键安装脚本**　脚本优先使用阿里云 OSS 镜像并校验 SHA-256。默认安装到 `/Applications`，无写入权限时改用 `~/Applications`。

```sh
curl -fsSL https://cdn.jsdelivr.net/gh/starixs/StarDive@main/docs/install.sh | sh
# 或使用 GitHub 官方源：
# curl -fsSL https://raw.githubusercontent.com/starixs/StarDive/main/docs/install.sh | sh
```

- **手动 DMG 安装**：下载 [StarDive-macOS.dmg](https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/StarDive-macOS.dmg) 拖入「应用程序」打开，按需授予屏幕录制、辅助功能与麦克风权限。运行时点击程序坞或菜单栏图标即可唤起。
- **开源自编译版**（需 Xcode 或命令行工具、Python 3.12 或 3.13，从当前 `main` 生成 `app/build/StarDive.app`；`make app` 使用本机稳定签名，重建后保留 macOS 权限）：

```sh
git clone https://github.com/starixs/StarDive.git && cd StarDive
make app && make open
# 国内镜像加速：make app-cn && make open
```

- **首次设置（当前 `main`）**　官方版先登录锐识账号，自编译版先选择模型与接入方式。在「权限与共享范围」核对所选屏幕和接收方，按需开启 macOS 权限。第三步查看「使用指南」，权限就绪后点「开始使用」。如显示「稍后授权」，可先完成设置，使用前再补齐权限。以后可右键点击菜单栏中的 StarDive 图标，选择「使用指南…」重看。
- **首次试用**　只共享一块屏幕。先移开这块屏幕上的敏感内容，再打开测试窗口。用 `make app` 从源码构建后，可在仓库根目录运行 `open -g app/build/FixtureApp.app`，把 FixtureApp 移到所选屏幕，用演示数据试操作。要按自己的指令练习搜索，请先选好能执行任务的模型。
- **唤起与语音**　首次设置后，点击程序坞里的 StarDive 即可唤起小岛。官方版默认用左 Shift + Z 切换收音。自编译版启用按住说话时，默认按 `⇧⌘Space` 唤起、按住 `⌃Space` 说话。若系统已用它切换输入法，默认按键可能改为 `⌃⇧Space`。实际按键以「设置 → 通用与快捷键 → 快捷键」为准。
- **旧版迁移与 Intel 适配计划**：由原名 `SeedDive` / `0.5.x` / `base` 升级时，应用标识与目录已更换为 `com.starixs.StarDive`，请先退出旧服务并重新授权；**Intel Mac（macOS 14+）适配计划**将于 2027 年 1 月启动，欢迎熟悉 `x86_64` 打包的开发者参与 [Issues](https://github.com/starixs/StarDive/issues) 或 [PR](https://github.com/starixs/StarDive/compare)。完整步骤见 [DOUBAO.zh-CN.md](DOUBAO.zh-CN.md)。

</blockquote>

</details>

<details>
<summary><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/windows.svg" width="17" height="17" valign="middle" alt="" /> &nbsp;<strong>Windows（10 / 11 x64）完整 3 步试用与版本差异</strong></summary>

<blockquote>

1. **选择模型**　确保已安装 WebView2。官方版先登录锐识账号，设置完成后可在「账号与语音 → 账号与积分」查看账号。[自编译桌面版](clients/windows-app/README.md)在「模型与语音 → 模型与服务」选择自有密钥、Ollama、自定义 OpenAI 兼容接口或本地演示，未提供锐识登录入口。
2. **选择共享屏幕**：在「隐私与安全」中选定一块要共享的屏幕（默认跟随开始共享时鼠标所在屏幕），核对共享范围与接收方（默认「前台」模式，移动鼠标可随时接管，也可按需切换「后台」模式）。
3. **完成设置**　在「使用指南」页点「开始使用」。官方版登录锐识后可使用连续语音，声纹录入可跳过。自编译版可以打字或在本机转写单次录音。点小岛麦克风开始录音，再点结束，最长 30 秒。**已选好模型和共享屏幕、相关设置未变时，非空转写结果会自动提交，无需按回车。** 要丢弃录音，请在录音中点小岛右侧的「停止任务」。

*注：[旧版 0.0.6](windows-ui/README.md) 设置与当前不同；[命令行版 MSI](clients/windows/README.md) 仅提供终端入口。*

</blockquote>

</details>

<details>
<summary><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-voice.svg" width="16" height="16" valign="middle" alt="" /> &nbsp;<strong>实时语音通道、本机离线转写与单屏严格隔离</strong></summary>

<blockquote>

- **千问实时语音（macOS / Windows）**：开通后确认共享并开启监听，可在多步任务中直接改口并支持打字指令混用，断线自动退避重连。
- **豆包实时音视频（macOS）**：本机检测到语音才连接转发所选画面与音频（含开口前最多半秒缓冲），按时长计费；静默约 5 秒自动断开云端并保留桌面会话，点小岛麦克风按钮「暂停聆听」（或按收音快捷键 / 双击 `Esc`）即可立即停传。
- **本机离线转写与隐私停麦**：在「设置 → 语音」可切换 **SenseVoice / Qwen3-ASR / 本机 Whisper** 将录音留在本地；锁屏、息屏、切换用户或静默 5 分钟自动停麦，单独说「停一下」或双击 `Esc` 立即取消任务。
- **单屏严格隔离（macOS / Windows）**：在「设置 → 隐私与共享」选择要共享的单一屏幕（支持「开始共享时鼠标所在屏幕」或指定具体显示器），会话全程只观察并操作所选屏幕，未共享屏幕的画面、指针、焦点与输入全部隔离。

</blockquote>

</details>

<details>
<summary><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-doubao.svg" width="16" height="16" valign="middle" alt="" /> &nbsp;<strong>实战案例：在 Mac 上用一句语音试玩 2048</strong></summary>

<blockquote>

1. 在单窗口浏览器打开 [2048 Classic](https://classic.play2048.co/)，关闭弹窗，确保地址栏、棋盘与计分器在共享屏幕内完整可见。
2. 在 StarDive 选择该浏览器所在的共享屏幕并切到 **后台** 模式，点一下棋盘退出地址栏编辑。
3. 说出 **「帮我玩到 2048」**（或直接输入文字）。StarDive 结合像素与辅助功能读数核对每一步，仅看见胜利与 2048 方块才报告成功；共享变更、焦点不符或双击 `Esc` 立即停止。详见 [逐步验证的本机策略](docs/adr/0001-native-input.md#逐步验证的本机策略)。

</blockquote>

</details>

<a id="use-it-from-other-agents-mcp"></a>

<details>
<summary><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/k-mcp.svg" width="16" height="16" valign="middle" alt="" /> &nbsp;<strong>连接其他 Coding Agent（MCP 服务 · 11 个工具与调用守则）</strong></summary>

<blockquote>

在源码目录运行 `make venv` 后，通过标准输入输出启动 MCP 服务（开源版可用 `FREEFALL_PROVIDER` 指定 Ollama 或自有密钥；官方版需先执行 `.venv/bin/stardive login`，未登录仅开放 `freefall_status`）：

```sh
FREEFALL_PROVIDER=ollama:qwen3-vl:4b-instruct .venv/bin/stardive mcp
```

当前暴露 11 个工具（保持 `freefall_*` 工具名兼容）：先调 `freefall_status` 检查模式与会话（不读截屏），经授权后再调用 `freefall_observe` 与动作工具；任务超时前务必先查状态，避免重复派发。完整客户端配置与评测方法见 [MCP-CLIENTS.md](MCP-CLIENTS.md) · [首击评测](scripts/bench_click.md) · [工具轨迹评测](scripts/bench_tools.md) · [回归方法](scripts/bench_regressions.md)。

</blockquote>

</details>

<details>
<summary><picture><source media="(prefers-color-scheme: dark)" srcset="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/linux-dark.svg" /><img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/linux.svg" width="17" height="17" valign="middle" alt="" /></picture> &nbsp;<strong>开发者工具：复现 macOS 浮窗问题与离线验收命令</strong></summary>

<blockquote>

按 `⇧⌘4` → 空格 → 点 StarDive 浮窗可单独截图（无需开启「让模型看到 StarDive」）。先执行一次 `make venv`，按排查场景运行：

| 想确认什么 | 在仓库根目录运行 |
|---|---|
| 系统能否截到真实浮窗 | `make ui-check`（模拟数据构建并只截浮窗，退出码 0 代表有效 PNG） |
| 检查某页面的浅/深色外观 | `app/scripts/ui-shots.sh check privacy dark`（支持 `island` / `popover` / `settings` / `privacy` / `history`） |
| 追踪浮窗出现或消失时机 | 另开终端运行 `make ui-log`，复现后 `Ctrl+C`（不含对话正文） |
| 离线渲染中英文界面布局 | `app/scripts/render-stardive.sh`（无需录屏权限） |
| 复盘 Seed-Realtime 诊断轨迹 | `make seed-trace` / `make test-seed-trace`（跑[离线场景](DOUBAO.zh-CN.md#复盘实时语音操作)） |

交接问题时请附预期差异与 `.scratch/ui-check-*/report.json` 及同目录脱敏截图。

</blockquote>

</details>

---

<a id="community"></a>

## 社区与贡献

<table>
<tr>
<td align="center" width="34%" valign="middle">
  <img src="https://cdn.jsdelivr.net/gh/starixs/StarDive@318967cb941a94dd0a42b9ccc61408d9ffb7e1d9/assets/readme/stardive-qq-qr.png" width="182" height="182" alt="StarDive QQ 交流群二维码" /><br /><br />
  <strong><a href="https://github.com/starixs/StarDive/discussions">GitHub Discussions</a> · QQ 交流群</strong><br />
  <sub>Discussions 提建议或扫码入群交流</sub>
</td>
<td align="center" width="66%" valign="middle">
  <p><strong>Contributors · 社区贡献者</strong> &nbsp; <a href="https://github.com/starixs/StarDive/graphs/contributors"><img src="https://img.shields.io/github/contributors/starixs/StarDive?style=flat-square&logo=github&logoColor=white&label=Contributors&color=0F766E&labelColor=18181B" alt="Contributors" valign="middle" /></a></p>
  <a href="https://github.com/starixs/StarDive/graphs/contributors"><img src="https://contrib.rocks/image?repo=starixs/StarDive&max=60&columns=9&v=0.0.35" alt="StarDive Contributors" width="100%" /></a><br /><br />
  <sub>感谢每一位提交代码、修复与建议的开发者 · <a href="https://github.com/starixs/StarDive/graphs/contributors">完整名单</a> · <a href="CONTRIBUTING.md">加入共建</a></sub>
</td>
</tr>
</table>

### Star History

<p align="center">
  <a href="https://www.star-history.com/?repos=starixs%2FStarDive&type=date&legend=top-left">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=starixs/StarDive&type=date&theme=dark&legend=top-left" />
      <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=starixs/StarDive&type=date&legend=top-left" />
      <img alt="Star History Chart" src="https://api.star-history.com/svg?repos=starixs/StarDive&type=date&legend=top-left" width="800" />
    </picture>
  </a>
</p>

---

<a id="credits"></a>

## 许可与版本来源

Starixs 在本仓库新增的 StarDive 原创代码与改动采用 [PolyForm Noncommercial 1.0.0](LICENSE) 非商业许可；独立发布前的既有历史提交继续按原 [MIT 许可](LICENSES/Freefall-MIT.txt) 公开，商业使用与详细范围见 [NOTICE.md](NOTICE.md)。

<details>
<summary><strong>查看历史分支、设计文档索引与项目致谢</strong></summary>

<blockquote>

- **[main](https://github.com/starixs/StarDive/tree/main)** 为 StarDive 0.0.35；参见 [设计规范](docs/design/README.md)、[控件与样式清单](docs/design/inventory.md) 和 [实现核对表](docs/design/implementation.md)。
- **[base](https://github.com/starixs/StarDive/tree/base)** 保留界面重构前的 `0.6.0` 基线；**[0.5.4 及更早版本](https://github.com/starixs/StarDive/tree/6cef0d7097869ab5fb561db0526790f887a751a3)** 保留早期实验记录（[原始基准报告](BENCHMARKS.md) 与 [整合记录](docs/base/upstream.md) 仅对应其历史环境）。
- 感谢早期上游社区及所有贡献者；StarDive 由 [@jiangjiangshishi123](https://github.com/jiangjiangshishi123) 发起并由 Starixs 团队与社区独立持续演进。品牌名称仅作兼容性说明。

</blockquote>

</details>

## [Starixs 对 Anthropic 的立场](NOTICE.md#anthropic-zh)

我们坚定支持「No Claude」倡议，坚决反对Anthropic的技术封锁与双重标准，并明确禁止Anthropic及其关联机构将Starixs的原创代码和文档用于任何形式的模型训练、微调或评测。

我们强烈谴责Anthropic一边享受全球开源社区的技术成果，一边以安全为名构筑技术壁垒、压制公平竞争、限制他人创新的不道德行为！我们拒绝为其技术垄断提供任何形式的支持，并呼吁全球开发者共同抵制此类行为！！！
