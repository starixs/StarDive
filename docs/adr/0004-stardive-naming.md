# 全仓与协作命名统一为 StarDive，彻底下线 Skydive 旧称

StarDive 早期在实时语音与快脑实验阶段沿用了旧称 `Skydive` / `SkyDive`，导致系统提示词、模型工具描述、Python 核心包目录、环境变量、本地密钥键名、macOS/Windows 客户端代码及团队协作中长期并存两套称呼，既造成模型身份自称不一致，也增加了跨端排查与协作理解成本。

## 决策

1. **确立单一规范名称 `StarDive`**：
   - 后续所有协作场景——包括系统提示词、模型工具描述、对外 UI 与错误文案、代码包名/目录名/文件名/类名/函数名/变量名/常量名、环境变量、本地存储与密钥键名、日志枚举、测试与基准、文档、Git 分支名与 PR 标题——统一使用 **`StarDive`**（小写标识 `stardive`，或具体技术域名称如 `qwen-direct`、`fastbrain`、`realtime`）。
   - **禁止新增**任何形式的 `SkyDive` / `Skydive` / `skydive`（含空格、下划线或连字符变体）说辞或代码符号。
2. **彻底清零、不保留代码内旧称双轨残留**：
   - 按风险域拆分为 3 个独立 PR 完成全仓统一，不保留旧称别名或回退兼容分支：
     - **阶段 1（提示词、ADR 与守卫）**：下线 `DEFAULT_SYSTEM_PROMPT` 与 `DoubaoSeedRealtimeAdapter` 工具描述中的旧称，确立本 ADR 及离线守卫测试。
     - **阶段 2（Python 服务端与核心包）**：将 `src/freefall/skydive/` 整体迁至 `src/freefall/stardive/`，统一常量（`RAIXIS_STARDIVE`）、环境变量（`STARDIVE_*`）、本地加密密钥键名（macOS Keychain `stardive-memory-key`、Windows DPAPI `.stardive_mem.dpapi`）、私有回放目录与 schema（`StarDive Replays` / `stardive-local-v1`）、诊断日志 `agent="stardive"`、测试与文档。
     - **阶段 3（macOS Swift 与 Rust/Windows 客户端）**：统一 Swift 源码与测试符号/文件名（`StarDiveReplay`、`stardiveForArk`、`StarDive Replays`、诊断白名单 `agent: ["stardive", "planner", "seed"]`）、Rust 注释与基准文件、以及协议文档描述（线协议字段名与上游 provider spec 字符串本身不含旧称，保持不变）。
   - 阶段 2 与阶段 3 共享两处跨端字面量（本地私有回放目录 `StarDive Replays` 与诊断日志 `agent="stardive"`），合入时应紧邻合并以保持两端一致。
3. **唯一允许的不可变历史例外**：
   - `.gitleaksignore` 中绑定历史 Git commit SHA 与当时路径的误报豁免记录（修改会导致历史提交密钥扫描误报）。
   - `NOTICE.md` 中指向外部上游仓库的真实 GitHub 链接（修改会导致外链失效）。
   - 本 ADR 中用于指明已退役术语的说明文字。
4. **全量切换的升级影响**：
   - 因本决策明确全量切换且不留旧称双轨代码，阶段 2/3 合入后：旧 `SKYDIVE_*` 环境变量需切换为对应 `STARDIVE_*` 变量；本地加密记忆库同步切为 `stardive-memory.sqlite` 并与 `stardive-memory-key` / `.stardive_mem.dpapi` 配对（清除记忆时同步清理旧 `fastbrain-memory.sqlite` 残留），确保升级后立即可用、不因旧密钥 MAC 校验失败而静默关闭持久化；旧 `skydiveForArk` 偏好与 `Skydive Replays` 目录不再沿用旧键，升级后按新 `StarDive` 键初始化。

## 验收与尚未覆盖

- 阶段 1 离线门禁：[`tests/test_stardive_naming_guard.py`](../../tests/test_stardive_naming_guard.py) 验证 `DEFAULT_SYSTEM_PROMPT`、`QwenDirectLiveAgent._effective_base_prompt()`、`brain.prompt.SYSTEM_PROMPT`、`DoubaoSeedRealtimeAdapter._ACT_TOOL`、本 ADR 及 macOS 本地化 UI 文案均不含旧称；同时回归 [`tests/test_voice_contact_homophone_prompt.py`](../../tests/test_voice_contact_homophone_prompt.py) 与 [`tests/test_fastbrain_longhorizon_convergence.py`](../../tests/test_fastbrain_longhorizon_convergence.py)。
- 阶段 2 与阶段 3 落地后，将在对应 PR 扩展命名守卫覆盖 Python、Swift、Rust 与现行文档全仓扫描（仅豁免上述 3 项不可变例外），并分别通过 Python `pytest`/`ruff`、macOS 双语 `app/scripts/test.sh` 与远端 CI Rust 检查。
- 尚未覆盖：阶段 1 仅完成系统提示词、工具描述与 ADR 规范，暂未改动线网真实模型联调、旧代码符号与包路径（由阶段 2/3 承接）。
