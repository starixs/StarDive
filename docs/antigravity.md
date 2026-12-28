# Google AI Pro / Ultra via Antigravity CLI

在开源版中，安装支持 ACP 图片输入的 [Antigravity CLI](https://antigravity.google/docs/install/?tab=cli)，运行 `agy login`，用 Google AI Pro 或 Ultra 个人账号登录。用 `agy login --status` 检查登录状态。在 macOS 引导页选择「使用 Antigravity」，或在命令行指定 `--provider agy:default`。如果应用找不到 agy，请将可信的可执行文件放在 `~/.local/bin` 下。

In the open-source edition, install an image-capable [Antigravity CLI](https://antigravity.google/docs/install/?tab=cli). Run `agy login`, choose your personal Google AI Pro or Ultra account, then verify with `agy login --status`. Select **Use Antigravity** in macOS onboarding or pass `--provider agy:default`. If the app cannot find agy, use a trusted installation under `~/.local/bin`.

`antigravity:` and `agy:` use the CLI default. To pin a model, use `agy:<modelId>` with an ACP model ID supported by your CLI. Login status indicates sign-in only. Google controls model availability and quota. Keep agy on Google account authentication with its default provider. The separate `gemini:` adapter uses an API key.

Each planner turn sends the conversation and approved screenshots to Google through a fresh local `agy acp` process. The CLI owns sign-in and may retain session history. StarDive passes images inline, uses a temporary working directory, drops inherited API keys and auto-approval variables, and declines ACP permission, file and terminal requests. Use a CLI profile without preapproved tools, hooks or MCP servers. The CLI can run its own configured tools independently of client permissions. StarDive rejects reported tool calls and incomplete turns before forwarding text to its command parser.

For a live check, share a test window containing a unique label and ask StarDive to read it. Confirm the label matches, then stop sharing. Offline tests use a fake CLI and exercise the protocol without using subscription quota.
