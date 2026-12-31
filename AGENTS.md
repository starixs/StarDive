# 桌面助手的开发约定

用户决定目标、共享范围和操作权限。模型描述要做什么，客户端在授权范围内完成动作。用户随时可以接管。

## 先判断谁负责

修改规划、实时语音、输入执行或任一客户端前，**先读**：
1. [脑与客户端统一契约规范](docs/design/client-contract.md) 与 [双端双向能力矩阵](protocol/client-contract/parity_matrix.json)（**硬约束：Mac 与 Windows 双向绑定，产品决策、交互与安全基线保持同等能力——Mac 不能脱离 Windows，Windows 也不能脱离 Mac**；单边改动必须双端同步，或在 `parity_matrix.json` 显式登记对端 `pending` 与追踪台账）；
2. [原生输入决策](docs/adr/0001-native-input.md)、[双模式执行决策](docs/adr/0003-two-mode-execution.md) 和 [StarDive 命名决策](docs/adr/0004-stardive-naming.md)。

沿实际调用链确认状态由谁创建、谁能修改、何时失效、谁负责释放。其余资料按任务选读。

| 改动 | 从哪里查 | 需要守住的边界 |
| --- | --- | --- |
| 规划、实时语音、MCP | [规划](src/freefall/brain/)、[实时语音](src/freefall/live/)、[MCP](src/freefall/mcp/) | 入口把请求转成动作序列。共享脑保持单一策略，禁止新增 `session.platform` / `sys.platform` 业务分叉（受 `protocol/client-contract/platform_forks_allowlist.json` 守卫）。 |
| 会话、审批、接管 | [会话](src/freefall/server/session.py)、[派发](src/freefall/server/dispatch.py)、[安全策略](src/freefall/safety/) | 会话协调执行顺序，逐条检查目标和权限。新画面、焦点变化或用户接管可能让排队中的动作失效；消费 `client.state` 须按真实线协议夹具（`client_state_cases.json`）验证。 |
| macOS 输入与安全 | [ClientSession](app/Sources/FreefallClient/ClientSession.swift) → [Executor](app/Sources/FreefallClient/Executor.swift) → [EventPoster](app/Sources/FreefallClient/EventPoster.swift) | 客户端核对共享范围和目标进程，且不得单边自造未入册错误码或脱离 Windows 的产品/安全策略（须同步更新 `parity_matrix.json` 与 `error_codes.json`）。 |
| 跨端契约与双端行为 | [双端契约](docs/design/client-contract.md)、[契约夹具](protocol/client-contract/README.md)、[协议](protocol/README.md)、[Windows 和 Linux 客户端](clients/README.md) | **开发期同步写入契约（Contract-as-You-Build）**：凡新增、修改或修复任何跨端能力、系统应用/URL/文件夹 `open` 解析规则、OS 输入合成保真不变量（硬件键码/扫描码）、UI/动效对齐规则或脱敏诊断观测字段，**必须在同一 PR 的开发阶段直接写入 `docs/design/client-contract.md`、`protocol/client-contract/parity_matrix.json`、共享 JSON 夹具与 `scripts/ci/check_contract_guard.py`**，对齐 Python、Swift、Rust 三端并运行三端契约测试，严禁留作事后补录或后续审计。 |
| 界面、权限、数据 | [设计规范](docs/design/README.md)、[安全与隐私](SECURITY.md) | 用户能看清共享对象、是否正在操作、如何停止。默认模式为 `drive`；仅在任务因错停止时弹右上角报错，未停任务单步失败保持静默并记入历史。 |

## 新增或修复动作

- 先搜同类命令、调用方和测试。现有命令能表达用户意图时，直接扩展对应平台的实现。按控件能力、交互语义和失败原因修复，避免按应用名或某句口令打补丁。
- 在接口层只提供当前模式需要的能力，在执行端独立校验。仅支持前台（`drive`，默认）和后台（`background`）两种执行模式；后台不得自动切到前台，只读保护走 `readonly_mode` 双端硬拒绝。提示词不能代替权限检查。
- 把回退留在一次动作内部。只有未执行或明确不支持才能换通道。超时、焦点不符或结果不明时停止并保留原因。区分已派发和已生效，后者需要控件回读或新画面等证据。
- 先排查状态归属和失效时机，再考虑缓存、开关、重试或新进程。替换内部路径时同步迁移调用方，保留已承诺的外部兼容性。
- 在进程边界校验输入。错误要能定位到阶段、动作和原因。日志与测试样本不带密钥、用户正文或真实画面。

## 验收与维护

- 修故障先用脱敏样本复现，改行为补回归。检查模型实际收到的接口、目标进程、执行次数和中断释放。测试等待明确的状态变化，避免靠延长等待或反复重跑掩盖失败。
- 按影响范围选检查。跨端契约分别跑 `python -m pytest tests/test_client_contract.py`、`app/scripts/test.sh --filter ClientContract`（macOS）与 `cargo test --locked --manifest-path clients/Cargo.toml -p freefall-client-core --test client_contract`。在项目虚拟环境里，实时动作跑 `python -m pytest tests/test_seed_control.py`，macOS 输入跑 `app/scripts/test.sh --filter FreefallClientTests`。协议、命令解析和安全规则分别对应 `make test-protocol`、`make test-lines-parity`、`make test-gate-parity`。环境准备和合入检查见[贡献指南](CONTRIBUTING.md)。
- 自动测试保持离线。改了界面，用模拟数据运行应用并只检查应用窗口。离线通过和真实应用验证分开报告。
- 当前行为查代码、测试和提交历史，设计意图查[架构决策](docs/adr/)。两者冲突时先查明偏差。新增或修改决策时链接能验证它的检查，写清尚未覆盖的部分。
- 本文件只保留跨任务、难从附近代码看出且违反代价高的约定。局部故障留在回归测试里。提交前逐文件核对差异，只提交本次改动。
