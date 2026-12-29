# Windows 端对齐单次任务 Token 上限设置与过程态失败反馈下线

macOS 端与共享 Python 快脑已将长任务资源护栏统一收敛为「单次任务上限」（默认 `0` 无限制，可选累计总消耗 `100 万 / 200 万 / 500 万 Token`，解除原 64 步与 5 分钟固定截断，仅保留客观死循环停滞熔断），并下线未停任务的过程态单步失败前端展示与灵动岛拖动避让复位。原前置 Windows 对标 PR 系列（`#780`、`#785`、`#788`、`#789`、`#790`）及 `#841–#844` 已合入 `main`，其中 Windows 灵动岛按显示器拖动与复位已在 `#785` / `#788` 落地，本台账剩余核心待办排入下一批次对齐。

## 待对齐范围

- **Windows 设置页（`clients/windows-app/ui` + `session_host.rs` / `bridge.py`）**：在 StarDive 快脑模式下的通用操作设置中增加与 macOS 一致的「单次任务上限」选择器（`无限制（默认） / 100 万 Token / 200 万 Token / 500 万 Token`），持久化本地配置并在启动/重连 Python 服务时注入 `FREEFALL_LIVE_MAX_TOKENS`（任务执行、收音或待确认期间禁用切换）。
- **Windows 灵动岛过程反馈（`clients/windows-app/ui/island.js` + `bridge.py`）**：下线现有 `stage === "failed_step"` 单步失败闪烁与错误反馈，仅在任务真正停止时于右上角展示停止原因，日志与历史照常记录。
- **Windows 灵动岛按显示器拖动与复位复核（`clients/windows-app`）**：核对 `#785` / `#788` 已落地的按显示器位置记忆、屏幕工作区钳位、右上角回答框避让、手势中断收尾及双击/`•••` 菜单「恢复默认位置」与 macOS `#419` 行为一致。

## 验证要求

- `tools/win_test.py` 跑通 `check-rust`、`check-tauri`、`check-node`（含 Playwright 设置页与灵动岛用例）及 `check-python`。
